# Pipeline monitoring with Isolation Forest and MAD

## December 29 comparison

Policy `pipeline_robust_v3` keeps the original rules and forest. It adds two read-only comparisons. Neither one changes the rule signals, incident lifecycle or operator guidance.

- `comparison.mad` uses up to 32 prior successful stages and needs at least 16. The adverse change is a rise in duration or a fall in output. Divide it by the larger of 1.4826 times the median absolute deviation and 5% of the median. An adverse score of 3.5 or higher is unusual. Fields with missing values or a nonpositive median are excluded.
- `comparison.calibrated_mad` requires 64 previous successes. The first 32 establish the reference and the following 32 estimate the 95th percentile for each usable field. A signal must exceed that percentile, 3.5 scale units and a minimum change of 50% in duration or 25% in records. Those floors are provisional design choices. Check `needed_for_calibration` for each stage. The next completed run is assessed after enough history exists.

Run `python -m ml.compare_pipeline` for the original comparison and `python -m ml.compare_pipeline --extended` for the additional 35% input reduction. Each uses distinct executions, fixed reference data and PostgreSQL temporary tables. The output files are under `ml/outputs`. Repeating the experiment measures new wall times. The initial v2 report is preserved separately from repeats.

On 192 held-out v2 runs, ordinary MAD found all 96 faults with 12 false alerts. Rules had two false alerts and found all 96. On 240 fresh extended runs, ordinary MAD found 103 of 144 faults with one false alert. Calibrated MAD found 112 with ten false alerts. The experimental MAD and directional forest combination found 112 with one false alert. Its 16 moderate detections were all on gzip and its earlier false alert count was 14. Keep that combination offline. These are controlled anomaly tests, separate from HTTP diagnosis coverage. See [the study guide](../docs/defense/ML-Study-Guide.md).

The existing AIOps worker now monitors registered batch pipelines, including Sentinel. This runs independently of HTTP diagnosis. The worker reads stored Prometheus metrics. It never runs a job on the monitored service.

## Inspect the running system

```powershell
$p = Invoke-RestMethod 'http://localhost:8000/services/sentinel/pipeline-anomalies?limit=5'
$p.history | Format-Table -AutoSize
$p.stages | ConvertTo-Json -Depth 7
$r = Invoke-RestMethod 'http://localhost:8000/incidents/34/diagnosis?include_advisory=true'
$r.advisory | ConvertTo-Json -Depth 8
```

The first call shows how much history each stage has and the latest stored results. The second example uses the original Sentinel database on the demo laptop. It shows up to 20 stage completions in the five minutes up to detection. The stage timestamps are collection times. These events can help an operator investigate the incident. Timing alone cannot establish the exact cause.

On 28 December 2026 the first backfill found 26 completed stages from seven process instances, including three failed stages. Ten process starts were visible in the raw metrics. Repeated scrapes of a completed stage contribute a single observation. For incident 34 the World Bank stage took 182.04 seconds against a median of 72.235 seconds from four earlier successful stages. The ACLED stage reported an error. Both observations came from telemetry. ML withheld a classification.

## Read the evidence

- `measurements` records duration in seconds, stage outcome, and optional source measurements. Missing record counts remain unknown. The fetch error fraction counts observed error increments divided by all observed fetch increments. A retry can produce a fetch error even if the stage succeeds.
- `rule_signals` reports an observed failure, fallback or fetch error. After four successful prior observations it can also flag a duration at least twice the median or output below half the median.
- `model` describes the separate Isolation Forest. The worker trains on up to 64 earlier successful completions of the same stage and service. A successful completion may still have used fallback data. Only varying features present across the current example and history enter the forest. The score is the negative of scikit-learn's score_samples. Higher values indicate more unusual measurements. It is not a probability.
- Fewer than four earlier successful completions yield no score. Four through fifteen allow a preview only. Sixteen or more permit an advisory comparison at a provisional cutoff of 0.60. A constant baseline yields `no_variation`. These are engineering choices, not validated production thresholds. The first backfill produced four preview scores and zero eligible ML classifications.
- The model cannot diagnose a particular cause by itself. Rule evidence supplies conditional guidance. Neither path in this module changes incident state, sends notifications or runs remediation.

## Deployment and data

Existing databases need migration 0008 in addition to 0007. A fresh database uses db/init.sql. The prepared laptop already has both migrations and the image. For a new checkout build the API image first.

```powershell
docker compose exec -T db psql -v ON_ERROR_STOP=1 -U aiops -d aiops -f /migrations/0008_pipeline_ml.sql
docker compose --profile ml-advisor up -d --no-build api ml-advisor
docker compose --profile ml-advisor logs --tail 20 ml-advisor
```

Register metric names and labels in [pipelines.yaml](../registry/pipelines.yaml) and allow them in the collector registry. The profile requires a single process identity at each poll, stage completion counters, cumulative durations and outcomes. Source gauges are optional. See the [telemetry contract](../docs/telemetry-contract.md). The separate tables ml_pipeline_progress, ml_pipeline_windows and ml_pipeline_predictions track processing, observations and advisory results. Update the policy version when changing feature or decision semantics. A new version or mapping creates separate records.

## Controlled validation

Run `python -m ml.validate_pipeline` from the project environment against local PostgreSQL. The runner measures SQLite batch writes and gzip compression with round-trip decompression. It injects 50 ms delays or reduces the input to one quarter. Each workload has 32 reference executions and 32 later evaluation executions. The evaluation fixes the reference history and holds all test runs out of fitting. Sixteen evaluation runs are healthy, eight delayed and eight shortened. All test records, including fault labels, use temporary tables and roll back. The runner saves measurements and predictions to `ml/outputs/pipeline_validation.json`. Timing varies by machine and load.

| Workload | Detector | Faults flagged / 16 | Healthy runs flagged / 16 |
| --- | --- | ---: | ---: |
| SQLite | Rules | 16 | 1 |
| SQLite | Isolation Forest | 8 | 3 |
| gzip | Rules | 16 | 0 |
| gzip | Isolation Forest | 16 | 4 |

The forest missed all eight partial SQLite outputs. Rules retained all 32 faults with one false alert. Using either signal would have produced seven false alerts. The forest remains advisory. These results measure controlled batch anomalies and cannot establish accuracy on Sentinel, other cloud services or HTTP root cause diagnosis.

Collect future independent runs before reassessing. Use the history endpoint to check progress. A stage with six successful completions needs ten more successful completions to fill the minimum reference history, then another stage completion to evaluate. Repeated scrapes and simply leaving the collector running on an idle pipeline do not add examples. Compare new findings against independently reviewed outcomes, including healthy periods, before considering an alert policy.
