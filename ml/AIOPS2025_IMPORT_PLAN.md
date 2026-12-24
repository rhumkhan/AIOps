# AIOps2025 benchmark import plan

Keep the external benchmark separate from the local `fault_labels` and
`ml_feature_windows` tables. The local feature pilot has a different target
and feature meaning, so the benchmark importer must write a reproducible
offline artifact with its own provenance.

## Evaluation task

Evaluate fault-type and fault-scope classification from telemetry windows
associated with the benchmark's injected incidents. A case UUID is one sample;
keep whole archive dates together when assigning evaluation folds so cases
from one daily environment do not cross between training and test.

## Inputs

- `groundtruth.jsonl`: case UUID, fault category/type, affected scope and
  instance, fault start/end, and modality-specific key observations.
- `YYYY-MM-DD/metric-parquet/`: APM and infrastructure metric Parquet files.
- `YYYY-MM-DD/log-parquet/`: hourly container logs.
- `YYYY-MM-DD/trace-parquet/`: hourly Jaeger spans.

## Processing boundary

`extract_aiops2025_features.py` reads one already-extracted local archive date,
selects telemetry from a fixed five-minute UTC window beginning at fault
injection, and writes aligned feature and metadata CSV files. It does not use
the annotated fault end time to define inputs, since that would be unavailable
at diagnosis time. The feature file has a `case_id` join column;
exclude it from model inputs. The metadata file holds the case UUID and labels.
Features contain numeric metric summaries, log record counts, trace counts,
duration summaries, and counts of spans with a nonzero numeric status code.
A nonzero status alone does not establish an error. Log messages, trace IDs, service
names, fault labels, natural-language descriptions, and annotated key evidence
are excluded from model inputs. Archive date, timestamps, labels, and IDs stay
in metadata.

Read selected Parquet columns and aggregate across observed entities in the
window. Each signal has a presence flag. The evaluator treats its measurements
as missing if there were no observations. Keep raw archives outside Git and
outside the operational AIOps database.

## Validation before training

1. Verify input case UUIDs match ground-truth UUIDs and archive dates.
2. Check UTC timestamps and fault interval boundaries.
3. Report case counts by fault type and scope, missing telemetry by modality,
   and feature missingness. A single archive date is only an extractor pilot,
   not enough data to claim model generalization.
4. Keep each case intact and group cross-validation folds by archive date, so
   cases from the same daily environment do not appear in both training and test.
5. Compare a random forest with majority-class and shallow tree baselines on held-out
   archive-date folds; report macro-F1, balanced accuracy, per-class recall,
   confusion matrix, and telemetry coverage.

This benchmark measures fault-type diagnosis after an incident window is
available. It does not replace or claim to outperform the platform's
threshold-based incident detector. Evaluate the detector separately against
the labeled fault-lab runs, as required by the project rules.

The June 19 archive checksum is verified before extraction. The dataset is
licensed CC BY-NC 4.0. Record attribution and the license with any derived
research artifact; do not use it commercially. Raw data and generated CSVs
stay under git-ignored `ml/data/` and `ml/outputs/`.

## Evaluation protocol

Use one case per row. Every case in this release starts at least 46 minutes
after the previous case, and each five-minute window fits within a single
Beijing archive date. The benchmark supplies injection time. Fifteen short
`pod kill` cases can include recovery activity in that window. Aggregation
across entities supports classification of the affected scope, but cannot
identify the exact service, pod or node that caused an incident.

The evaluator checks case IDs against both input files, validates time
windows and keeps only numeric measurements and coverage flags. It excludes
summaries of cumulative `_total` counters because the external extractor
does not track resets per entity. The imputer learns each column's median
on the training days. A feature missing throughout those days gets a zero
fill. An absent signal also has its own coverage flag.

Hold out each of the 17 labeled days once. For both prediction tasks, fit
these three models on the other 16 days using the same folds.

- Majority class in that training fold.
- Decision tree with maximum depth 4 and at least 8 cases per leaf. It
  learns numeric thresholds using the training fold only.
- Random forest with 200 trees, balanced class weights and random seed 42.

Pool the held-out predictions across folds. Macro-F1 gives every class
equal weight. Balanced accuracy averages recall across classes. The JSON
report also gives the class order for each confusion matrix (rows show
true labels and columns show predictions). The forests refitted on all
400 rows are offline artifacts. Any future parameter tuning should use
inner training folds or a new independent evaluation set.

## Run the sample extractor

After extracting the June 19 archive under
`ml/data/aiops2025/sample/2025-06-19`, run:

```powershell
python -m pip install -r ml/benchmark-requirements.txt
python ml/extract_aiops2025_features.py --archive-date 2025-06-19
```

The extractor processes only cases whose full labeled interval maps to the
selected Beijing-time archive date. Features use the first five minutes from
fault start and do not use the ground-truth end time. It emits numeric features
and metadata; it does not train a model or connect benchmark records to the
operational AIOps database. Once the labeled daily archives are downloaded,
`build_aiops2025_dataset.py` verifies their checksums, extracts the dates,
runs the per-day extractor, and verifies that all 400 case IDs were combined:

```powershell
python ml/build_aiops2025_dataset.py
```

## Pilot result

The June 19 archive (555,227,586 bytes; publisher MD5
`19fcd4e7067f7c2f93a96b9ed76f1884`) was verified and extracted. The pilot
produced 24 aligned cases across 11 fault types, with metrics and logs for all
24 and traces for 23. The feature CSV has 844 numeric columns plus its
`case_id` join key; labels and provenance are in the separate metadata CSV.
The pilot validated the extraction path. See [the full workflow](README.md)
for evaluation across archive dates.
