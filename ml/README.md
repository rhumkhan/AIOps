# Machine learning in AIOps

See [pipeline anomaly detection](PIPELINE.md) for the Sentinel integration,
data requirements, Isolation Forest and controlled comparison with rules.

Start with [the detection-time model and advisory worker](ADVISORY.md)
for the current 11-feature training workflow, results and API. The
30-second windows below describe the earlier pilot.

For the external 400-case diagnosis experiment, see the
[benchmark workflow](#external-benchmark-aiops-challenge-2025).

## Local fault lab

This first dataset supports a narrow task: **classify the fault type for a
fault-lab incident that the threshold detector already opened**. It does not
train an outage detector or predict user impact.

## Feature window

For each detected `fault_labels` row, the builder reads the 30 seconds ending
at that incident's `detected_at` timestamp. It derives numeric metric summaries
and log counts by severity. Gauge metrics get count, mean, min, max, first,
last, delta, and standard deviation. Prometheus-style `_total` counters get a
reset-aware increase instead of a potentially negative delta. Counter resets
are recorded in a separate quality column. It does not use incident evidence,
message text, fault names, run IDs, or the synthetic log marker as model inputs.

Each row is stored in `ml_feature_windows`; the original rows in `metrics`,
`logs`, and `otel_payloads` remain untouched. `run_id`, label, timestamps, and
`split_group_id` are metadata outside the feature JSON. Overlapping windows
share a split group so they cannot land on opposite sides of a train/test split.
Exclude rows with `counter_reset_count > 0` from the first training pass because
the metric window includes a target restart and may mix separate runs.

The current five-per-type set is a small pipeline and rule-consistency pilot.
Collect more independent runs with varied fault duration and signal strength
before reporting model quality. At least dozens of independent runs per type
are preferable for a meaningful test set; this is a practical target, not a
universal minimum. Never split windows from one run or overlapping run group
across training and test data.

## Prepare the feature rows

Apply both migrations to an existing database (0004 links labels to incidents
and creates the feature table; 0005 adds counter-reset quality tracking):

```powershell
docker compose exec db psql -U aiops -d aiops -f /migrations/0004_ml_feature_windows.sql
docker compose exec db psql -U aiops -d aiops -f /migrations/0005_feature_counter_reset_quality.sql
```

Then build or refresh the derived feature rows:

```powershell
docker compose --profile ml run --rm --build feature-builder
```

The operation is repeatable: rebuilding updates each label's `v2` row rather
than duplicating it. Existing `v1` rows are retained for comparison. New fault
scenarios should be recorded after applying the migrations so their
`incident_id` is linked explicitly.

Inspect the pilot rows:

```powershell
docker compose exec db psql -P pager=off -U aiops -d aiops -c "SELECT label, COUNT(*) AS examples, COUNT(DISTINCT split_group_id) AS split_groups, COUNT(*) FILTER (WHERE counter_reset_count = 0) AS reset_free_examples FROM ml_feature_windows WHERE feature_version = 'v2' GROUP BY label ORDER BY label;"
```

No model is trained by this step. The next stage is a run-grouped train/test
comparison against the existing threshold rules, once there are enough varied
and independent runs.

## External benchmark: AIOps Challenge 2025

The offline benchmark uses [AgenticOpsEval's AIOps Challenge 2025](https://www.aiops.cn/gitlab/aiops-live-benchmark/agenticopseval/-/tree/main/AIOps2025).
Its labels cover 400
injected cases with fault type, affected scope, injection times, and annotated
key evidence across metrics, logs, and traces. The raw telemetry is Parquet
and is organized into daily archives. The dataset is licensed CC BY-NC 4.0;
keep attribution with research outputs and do not use it commercially.

Place `groundtruth.jsonl`, `input.json`, `checksums.md5` and the daily
`.tar.gz` files in `ml/data/aiops2025/`. Run these commands from the project
root with Python 3.11.4+ or Python 3.12+. The benchmark runs locally without
Docker, Sentinel or PostgreSQL.

```powershell
python -m pip install -r ml/benchmark-requirements.txt
python ml/inspect_aiops2025.py --dataset-root ml/data/aiops2025
python ml/build_aiops2025_dataset.py --workers 3 --resume
python ml/evaluate_aiops2025.py
```

The audit maps UTC timestamps to Beijing archive dates. The builder checks
the 17 labeled archives against the published checksums and extracts each
day into a temporary folder. June 29 has no labeled cases. Use `--workers 1`
to reduce memory and disk use. Omit `--resume` to rebuild all daily outputs.

The evaluation holds out one whole day at a time and predicts fault type
and affected scope (service, pod or node). It uses the first five minutes
after a known injection. The [benchmark plan](AIOPS2025_IMPORT_PLAN.md)
describes the inputs, baselines and limits. Read the
[400-case results](AIOPS2025_RESULTS.md) for measured scores and common mistakes.

Generated files are local to `ml/outputs/`.

| File | Contents |
|---|---|
| `aiops2025_case_manifest.csv` | Label audit and annotated evidence availability |
| `aiops2025_features.csv` | Numeric telemetry summaries with a case ID for joining |
| `aiops2025_metadata.csv` | Targets, time windows, checksums and telemetry coverage |
| `aiops2025_predictions.csv` | Predictions for each case from its held-out fold |
| `aiops2025_evaluation.json` | Scores, class support, recall, confusion matrices and missing data |
| `aiops2025_forests.joblib` | Two offline forests refitted on all cases, preprocessing and column order |

## Experimental request classifier

The full benchmark model needs 780 inputs, many specific to its deployment.
For connected services we evaluated a separate random forest using 16
features from three request gauges. Run from the repository root after
building the benchmark CSVs with the dependencies in `ml/benchmark-requirements.txt`.

```powershell
python -m ml.train_request_model
```

Five observations per signal were available for 397 of 400 incidents.
The inputs are the minimum, maximum, first, last and population standard
deviation for traffic, latency and error fraction, plus mean error fraction.
Traffic and latency summaries are divided by their own five-minute means.
The benchmark's error percentages are converted to fractions.

| Classifier | Accuracy across 17 held-out days | Macro-F1 |
|---|---:|---:|
| Majority class | 11.34% | 0.0113 |
| Shallow tree | 22.42% | 0.1707 |
| Random forest | 28.97% | 0.2522 |

The API withholds suggestions when a feature is outside its training range
or the top score is below 0.50. Applying both checks within each fold left
**59 of 397 cases** (14.86% coverage), with **36 correct top choices**.
The scores are uncalibrated. The experiment starts at known injection
times and uses namespace aggregates. The API starts at rule detection and
uses service measurements. Accuracy on connected apps remains unknown.

The script writes `ml/outputs/request_evaluation.json` and refits on all
usable cases for `ml/outputs/request_model/forest.joblib`. Only load
locally trained artifacts. Both files stay outside Git. The API uses the
[optional service mapping](../registry/diagnosis.yaml). A service without
a reviewed mapping still gets its original rule evidence and `ml.status`
of `not_enabled`.

### Eight-gauge comparison

Run `python -m ml.train_request_model --extended` to evaluate both profiles
on identical cases, holding out one archive day at a time. The expanded
profile keeps all 16 original inputs and adds six summaries each for
response rate, timeout rate, maximum latency and client and server error
fractions. The six summaries include the mean in addition to the five
statistics above. Response and timeout measurements use the window's
mean request rate as their denominator. Maximum latency uses the window's
mean request duration. This keeps the ratios unchanged when converting
one-minute counts to rates or converting both durations to seconds.

| Profile | Accuracy before filtering | Macro-F1 | Suggestions | Correct suggestions |
|---|---:|---:|---:|---:|
| Three gauges, 16 inputs | 115/397 (28.97%) | 0.2522 | 59/397 | 36/59 |
| Eight gauges, 46 inputs | 151/397 (38.04%) | 0.3479 | 74/397 | 64/74 |

The expanded forest corrected 52 mistakes and introduced 16. It beat
the eight-gauge shallow tree (27.20% accuracy, 0.1639 macro-F1).
The same range and score checks withheld 323 suggestions. The remaining
74 covered only six predicted types out of 18. In particular, even before
filtering, the expanded forest missed all 15 pod kills and classified
only 3 of 21 network loss cases correctly. These results are exploratory.
Validate on independent, labeled service runs before operational use.

The comparison writes `ml/outputs/request_comparison.csv` (paired held-out
predictions) and `ml/outputs/request_v2_evaluation.json` (both profiles,
including class breakdowns). The extended model is refitted and saved
separately as `ml/outputs/request_model/forest_v2.joblib` only if it beats
the majority, shallow tree and three-gauge forest on macro-F1. The API
selects it only for the [complete eight-gauge mapping](../docs/telemetry-contract.md#optional-request-classifier).

### Live validation

Follow the [loopback request lab](../scenarios/README.md#live-request-classifier-validation)
to exercise the collector, detector and five-minute classifier on fresh traffic.
Each paired run contributes two separate labels to one split group. These
observations are excluded from the external benchmark. The JSON and HTML
reports distinguish incorrect predictions from missing data and abstentions.
The stored evaluation preserves the first result for each label.

#### First paired run, 2026-12-22

Run `addce733-3403-4180-8ff4-8f6ff0d96adc` used local artifact SHA-256
`e887870b8e4b9615e72fd471c166276b499b091f6bda0804e6022e12cd7efdbf`.
The collector detected both injections. Both incidents resolved automatically.

| Injection | Local incident | Detection | Resolution after removal | Observed change |
|---|---:|---:|---:|---|
| HTTP 500 code error | 32 | 5.00 s | 25.01 s | Peak one-minute error rate reached 10.36% and returned to zero |
| Simulated network delay | 33 | 5.02 s | 25.03 s | Mean reported latency rose from 19.3 to 72.2 ms and recovered to 20.3 ms |

Both windows supplied 40 selected gauge readings and 46 derived features.
The input range check stopped both rankings before scoring. The minimum
response rate divided by mean request rate was 0.993 and 0.986, above the
training maximum of 0.955. The ratio of mean per-minute maximum latency
to mean latency was 2.61 and 3.31, below the training minimum of 4.64.
Other features also fell outside the training range for incident 32.

Prediction coverage was 0/2. There were no ranked cases on which to compute
accuracy. These local requests had steadier traffic and smaller latency
peaks relative to their averages than the benchmark examples. Review how
both sources count responses and aggregate latency before retraining.
Reserve independent future runs for evaluating changes to the classifier.

### Experiment using a pre-incident baseline

Suppose a service usually takes 20 ms to respond. A 60 ms response takes
three times as long. The same 60 ms response is typical for another service
whose usual latency is 60 ms. This experiment measures that difference.

From the repository root, after preparing the AIOps2025 data and installing
the benchmark requirements, run the following commands.

```powershell
python -m ml.extract_request_minutes
python -m ml.compare_request_baseline
```

The extractor verifies archives before reading the namespace request data.
It caches the minute rows under `ml/outputs/request_minutes/`. The comparison
reconstructs the original incident features and checks them against the
existing CSV. Training excludes identifiers, fault labels from inputs,
recovery times and descriptions. The target is still the injected fault type.

| Time relative to injection in the benchmark or detection in the lab | Use |
|---|---|
| −4 to −1 minutes | Median of three readings for each reference measurement |
| −1 minute to start | Leave a gap to reduce the risk of mixing early symptoms into the reference |
| Start to +5 minutes | Compare five readings with the reference |

For traffic and both latency gauges, divide by the reference median. For
errors, subtract the earlier fraction. For responses and timeouts, first
divide each by requests in the same minute, then subtract the earlier
median ratio. Subtraction also works when the usual error rate is zero.
Six statistics for each of eight signals yield 48 inputs. The comparison
uses the same 200-tree random forest configuration, day splits and
0.50 minimum score for both representations. Each fold estimates allowed
feature ranges from its own training days.

Three cases lacked complete incident measurements and two lacked a required
minute. The paired comparison therefore uses 395 cases from 17 days.
The original V2 experiment above used 397. This comparison refits V2 on
the same 395 cases as the candidate.

| Model | First choice correct before filtering | Macro-F1 | Suggestions | Correct among suggestions |
|---|---:|---:|---:|---:|
| V2, incident only | 151/395 (38.23%) | 0.3449 | 79/395 (20.00%) | 68/79 (86.08%) |
| Earlier baseline | 169/395 (42.78%) | 0.4019 | 114/395 (28.86%) | 97/114 (85.09%) |

The candidate corrected 46 first choices and introduced 28 mistakes.
It improved on 11 held-out days, tied on three and declined on three.
For network delay it rose from 19 to 24 correct out of 25. For I/O faults
it fell from 10 to 3 out of 28. After filtering it issued 29 more correct
suggestions and six more wrong ones. These results are exploratory.
They cannot establish performance on unrelated applications.

Open `ml/outputs/request_baseline_comparison.html` for the paired results.
The matching CSV contains held-out decisions and the JSON contains detailed
metrics. Run `python -m ml.request_baseline_report` to render the saved CSV
again. The research model `ml/outputs/request_baseline_offline.joblib`
is outside the API model directory. V2 remains the eight-gauge API model.

#### Swapped lab run on 2026-12-24

Run `a9e2e24f-ad49-46f4-9117-7dfcdae2b5a3` used a separate local
PostgreSQL database during a Docker update. Its incident IDs are local
to that database. Both injections were detected and resolved. Service A
had simulated delay and reached 3.52 times its reference latency in the
selected minutes. Service B returned HTTP 500 errors and its highest
one-minute error fraction across all fault scrapes was 10.36%.

Both models withheld both predictions. In the baseline experiment the
response count divided by the request count was exactly one for every
selected minute, even when a response had HTTP status 500. The ratio's
standard deviation was zero, below the training minimum of 0.000226.
That alone prevented a ranking for service A. Service B also exceeded
the training ranges for variability of overall and server error rates.
The lab counts every completed HTTP response, including errors, and
only timeouts reduce its response count. Compare this definition with
the benchmark and evaluate a model without response-count features on
fresh runs before considering adoption. The range checks remain unchanged.

### Response-rate ablation

Run `python -m ml.compare_request_baseline --without-response` after the
earlier paired comparison. This experiment drops all six summaries of
response rate from the forest inputs. The lab still collects all eight
gauges, so both models see the same eligible windows. This experiment
does not establish support for a service missing a gauge.

| Offline forest | First choice correct | Macro-F1 | Issued | Correct | Wrong | Withheld |
|---|---:|---:|---:|---:|---:|---:|
| Baseline, 48 inputs | 169/395 | 0.4019 | 114 | 97 | 17 | 281 |
| Reduced, 42 inputs | 168/395 | 0.4021 | 116 | 93 | 23 | 279 |

Before filtering the change fixed 14 cases and broke 15. After filtering,
accuracy among suggestions fell from 85.09% to 80.17%. The near tie in
macro-F1 is no basis for a reliability claim. Keep both models offline.
The files `request_response_ablation.csv`, `request_response_ablation.json`
and `request_no_response_offline.joblib` live under `ml/outputs/`.

For a fresh paired lab run, with the matching local API and database running,
use the following commands from the repository root. Substitute the run ID
printed by the first command in the remaining two commands.

```powershell
python -m scenarios.run_request_lab --baseline --variable-load
python -m ml.evaluate_request_lab <run-id> --without-response
python -m ml.defense_report <run-id>
```

The traffic generator changes its request interval every 45 seconds
independently of the injection. The replay reads the run's original
PostgreSQL measurements and verifies the paired cases and 48-input results
match across both benchmark comparisons. Open `ml/outputs/defense_<run-id>.html`
locally. The saved file works without a database or internet connection.

### Local operational examples

The [diversity runner](../scenarios/README.md#eight-controlled-workloads)
creates one group of eight concurrent injections. Its evaluator exports
`diversity_lab_<run-id>_features.csv` and `diversity_lab_<run-id>_labels.csv`
under `ml/outputs`. The zero-based label row index refers to a data row
after the features header. Keep each file pair together.

The 56 numeric inputs in `service_diagnostics_v1` consist of the 46
V2 request inputs, seven peak changes from the reference median and
three counter increases across five incident readings. The new columns
describe local service behavior. They cannot substitute for the 62-input
benchmark's node and pod summaries. Keep all samples from one run in
the same split. The local models below are separate from the API models.

The [batch runner](../scenarios/README.md#collect-a-resumable-batch)
combines completed groups into `diversity_batch_<name>_features.csv`
and `diversity_batch_<name>_labels.csv` using the same row index convention.
The matching `_summary.json` file counts injections, detections, recoveries,
rule matches, withheld rule hypotheses and model statuses separately.
`outside_range_by_feature` counts how often each input exceeded the
model's training range in either direction. A case can flag several inputs.
`by_fault_and_handler` shows how each fault performed on the inventory
and shipping fixtures, including how many usable rows each produced.
The number of examples can be lower than the number of injections.
The two fixtures share a harness. Success on both still requires a
separate test on an independently implemented application before
drawing conclusions about deployment.

#### Initial two-run check on 2026-12-25

The first run used variable traffic with rotation 0. The second used
steady traffic with rotation 4, moving each fault to the other handler.
The detector opened and resolved all 16 incidents. The evaluator matched
one operational signal to the injected cause in 14 cases. For both
simulated delivery delays, the evidence showed a slowdown without
isolating its cause. V2 withheld every prediction because at least one
input was outside the training range. The most frequent flagged input
was `max_latency_seconds.mean` in 11 cases.

These 16 rows form only two groups. Both traffic and assignment changed
between runs, so this check cannot isolate the effect of either change.
The balanced schedule above pairs rotations under the same traffic
profile for future comparisons.

#### Offline training on rotation_v1

Run `python -m ml.train_diversity_model --batch rotation_v1` from the project
root using the API, collector and benchmark Python dependencies. Keep the
batch exports and each original run's JSON and CSV files in `ml/outputs`.
The audit checks row alignment against those files, distinct IDs, complete
classes, finite features and nonoverlapping five-minute windows across runs.

The December 26 batch combined the two initial runs with 16 new rotations.
Each of the eight labels has 18 examples. All 144 incidents were detected
and resolved. The existing V2 API model withheld 141 cases outside its
training range and three with inconclusive scores.

Each row was tested once per experiment. The first test excluded the
current run from training. The stricter test also excluded all examples
from the test handler, leaving 68 training rows in each fold. Only the
logistic regression uses standardization, fitted inside each training
fold. Each candidate withholds an answer if any selected feature falls
outside the training fold's range or the highest score is below 0.5.
These scores are uncalibrated. Results below use the stricter test.

| Method | Inputs | Raw first choices correct | Correct issued | Wrong issued | Withheld |
|---|---:|---:|---:|---:|---:|
| Operational rules | Direct signals | n/a | 122 | 0 | 22 |
| Decision tree | 56 | 122 | 67 | 1 | 76 |
| Standardized logistic regression | 56 | 144 | 79 | 0 | 65 |
| Random Forest, request only | 46 | 51 | 13 | 7 | 124 |
| Random Forest, all | 56 | 144 | 73 | 0 | 71 |
| Random Forest, operational changes only | 10 | 144 | 121 | 0 | 23 |

The ten operational changes include direct consequences of the injected
faults, such as worker restart counts. Both handlers use the same harness.
Every case has exactly one of eight known faults. A model may identify
simulated delivery delay by elimination, even without network evidence.
Rules withheld all 18 such cases, three CPU cases and one database case.
Test independent workloads, unknown faults and normal traffic before
considering a live change.

The `diversity_batch_rotation_v1_evaluation.json` report stores held-out
predictions in label order. Only after scoring, the script fits two
offline forests on all rows and saves `_offline_full_forest.joblib`
and `_offline_operational_forest.joblib` alongside the report.

#### Held-out search application

The [search experiment](../scenarios/README.md#held-out-document-search-application)
used a different HTTP implementation, workload and database. The two forests
were frozen before collection. Run `8261e23e-9c56-400b-b459-1d73e960c4f9`
detected and resolved four incidents with no alert on the healthy control.
Detection took 5.01 to 5.04 seconds and recovery was recorded 25.07 to
25.14 seconds after the faults were removed.

| Injected case | Specific operational rule | 10-input forest after score and range checks |
|---|---|---|
| Code error | Code error | Withheld due to exception count outside training range |
| SQLite delay | SQLite delay | SQLite delay |
| Rate limiting | Withheld | Incorrectly suggested simulated delivery delay |
| Admission delay | Withheld | Incorrectly suggested simulated delivery delay |

The 56-input forest withheld all four. In a separate offline check on
healthy traffic the 10-input forest also suggested delivery delay with
a score of 0.93. No incident or user-facing diagnosis was created for it.
Requiring a matching operational signal removed the false suggestions
but left only the database diagnosis. This check depends on the same
signals as the rules. It provides no independent confirmation.

The training set always contained a known fault. The search test shows
that a high score within the training ranges can still be wrong when the
cause is unfamiliar. Keep the forests offline. One example per condition
cannot establish a production error rate.

#### Healthy controls and unsupported causes

Run `python -m ml.train_selective_diagnosis` with the lab database and
the original rotation_v1 files available. The script reads PostgreSQL
in read-only mode and writes `ml/outputs/selective_request_v1.json`
and `ml/outputs/selective_request_v1_offline.joblib`. The API does
not load this model.

The experiment pairs each injection with a clean period on the same
endpoint. The three reference readings are from the four minutes before
injection, with the final minute excluded. For the healthy control, the
first reading is the reference and the following two are observations.
For the fault, the third reading is the reference and the observations
are the first two minutes after detection. Counter increases use the
last poll before the observation window as their starting value.

The 11 inputs measure sustained latency and error increases, the fraction
of latency attributable to added database and CPU time, dependency errors,
buffer changes and three counter increases per request. Each input takes
the smaller change across the two observations. Missing measurements and
counter resets invalidate a pair. No injected labels enter the features.

An 80-tree class-balanced Random Forest learns seven directly observable
fault types, a healthy class and a class for insufficient evidence.
The latter uses simulated delivery delays because the service lacks
measurements that isolate the network path. A score below 0.5 or any
input outside its training fold's range also yields insufficient evidence.
Scores are uncalibrated. A healthy classification must never close an
incident or override measured symptoms.

Both windows stay together when the run and handler are excluded.
An additional experiment removes the tested fault type from every
training run and checks for wrong attributions. The search application
is replayed after fitting and contributes no training rows. Its results
were previously inspected, so it is a regression test. Fresh applications
are still needed for independent evaluation.

On December 26 the grouped test classified all 144 clean windows as
healthy. For the 126 directly supported faults it gave 117 correct
causes, nine abstentions and zero wrong causes. It withheld all 18
simulated delivery delays. All 126 extra class-exclusion tests triggered
the range check, leaving rejection of in-range unknowns unproven.
In the separate five-case search replay the model identified the code
error and withheld the other four cases, including the healthy control
and the database delay. The rules identified both known search faults.

#### Offline confidence calibration

Run `python -m ml.calibrate_selective` with the same database and exports
as the selective classifier. Each outer fold excludes a run and a handler.
Three inner folds split the remaining runs into blocks, keeping both
windows of each pair together. Each class gets a sigmoid fitted to scores
from forests that excluded the corresponding calibration runs.
The raw and calibrated candidates then use the same outer training rows.
The search replay contributes neither training nor calibration examples.

The report in `ml/outputs/selective_request_v1_calibration.json` stores all
nine probabilities per held-out window. Probability metrics include all
288 windows before withholding. Lower values are better. Brier score sums
squared errors over classes before averaging over windows. Expected
calibration error (ECE) uses ten equal-width bins of the top score.

| Candidate | Multiclass Brier | Log loss | ECE | Correct causes issued | Wrong causes issued |
|---|---:|---:|---:|---:|---:|
| Raw | 0.01259 | 0.05571 | 0.05061 | 117 | 0 |
| Sigmoid | 0.00638 | 0.07027 | 0.06741 | 117 | 0 |

No final lab decisions changed. All first choices were correct on these
controlled windows, limiting what the experiment can establish about
confidence on mistakes. In the five-case search replay, calibration
correctly recognized the healthy control but also raised the incorrect
healthy score for HTTP 429 traffic from 0.475 to 0.875. The client-error
increase was outside the training range, so both candidates withheld it.
Keep the score experimental and retain the range check.

#### Offline hybrid diagnosis

Run `python -m ml.evaluate_hybrid` against the original lab database with
the rotation_v1 exports and `selective_request_v1.json` available. It
matches saved predictions to the original run, service and incident,
reads five minutes of telemetry, and writes `ml/outputs/hybrid_diagnosis_v1.json`.
Only the evaluator reads injection labels. The decision function receives
measured evidence and a guarded prediction. The live API is unchanged.

A single direct operational signal takes priority. Model disagreement
is flagged for review. Multiple competing signals leave the cause open.
When the existing rules found no sustained symptom, a candidate timing
rule checks for at least a 50% latency increase together with a doubling
of processing time over two consecutive minutes. The same minutes must
point to processing and a single dominant CPU or database change. The
hybrid also requires an in-range model choice matching that change.
The comparison evaluates the candidate rule without ML as well.

| Method | Correct lab causes | Wrong | Withheld | Correct search causes out of four |
|---|---:|---:|---:|---:|
| Original rules | 122 | 0 | 22 | 2 |
| Selective forest | 117 | 0 | 27 | 1 |
| Expanded timing rule | 126 | 0 | 18 | 2 |
| Hybrid | 126 | 0 | 18 | 2 |

The hybrid retained nine direct rule diagnoses when ML abstained. It
added three CPU cases and one database delay versus the original rules.
Both the hybrid and expanded rule withheld all 18 simulated delivery
delays and both unfamiliar search cases. The timing condition was
developed after inspecting these cases. The comparison therefore shows
no incremental benefit from ML on this replay and needs fresh validation
before deployment. Rule and model rely on overlapping measurements.

#### Fresh CSV export validation

The [CSV experiment](../scenarios/README.md#csv-export-validation-with-frozen-rules-and-model)
used the existing selective forest and rules without fitting or threshold
changes. Run `3904e061-7cdc-41b7-a6b6-a8e0b6874512` on December 26
detected five of five injected faults in 5.02 to 5.09 seconds. All five
resolved 20.10 to 25.11 seconds after injection stopped. The clean
control produced no alert.

| Condition | Incident | Original rules | Selective forest | Expanded rules | Hybrid |
|---|---|---|---|---|---|
| Code error | 165 | Correct | Correct | Correct | Correct |
| SQLite delay | 166 | Withheld | Correct | Correct | Correct |
| Handler CPU work | 167 | Withheld | Correct | Correct | Correct |
| Capacity rejection | 168 | Withheld | Withheld | Withheld | Withheld |
| Encoder lock wait | 169 | Withheld | Withheld | Withheld | Withheld |

Both unfamiliar cases were within every training feature's range. On
capacity rejection the forest's first choice was code error with a
score of 0.2125, below the 0.5 threshold. On the encoder lock wait it
selected insufficient evidence with a score of 0.6875. These scores
are uncalibrated. The hybrid and expanded rule produced identical
diagnoses. The CSV handler shares the search harness, and one example
per condition is insufficient to estimate performance on other apps.

#### Shadow API comparison

The [shadow endpoint](../README.md#preview-hybrid-diagnosis-in-shadow-mode)
reuses the uncalibrated selective forest and hybrid policy for explicitly
registered services. A separate pinned copy of the offline artifact is
used solely for comparisons. The API looks up no labels during inference.
The normal response, incident state and notifications remain independent
of these predictions. Only the comparison log is opt-in via
`AIOPS_HYBRID_SHADOW`. The API does not train models.

### Transfer between named fault targets

Run `python -m ml.validate_service_transfer` after preparing the benchmark.
See `ml/outputs/service_transfer.json` for the held-out predictions.
The same 317 cases were scored across both tests. The other 80 complete
request cases had no named service or endpoint and could only enter training.
The 17 archive days were divided into three contiguous blocks. The control
holds out one block at a time. The stricter experiment also excludes every
training case naming any of the test case's targets in service, source or
destination. The 14 distinct targets produced 70 target-set and block
combinations. Only the splitting code sees the service names.

| Inputs | Held out | First choices correct | Issued | Correct issued | Wrong issued |
|---|---|---:|---:|---:|---:|
| 46 | Dates | 105/317 | 49 | 39 | 10 |
| 46 | Dates and targets | 28/317 | 17 | 0 | 17 |
| 62 | Dates | 150/317 | 59 | 51 | 8 |
| 62 | Dates and targets | 65/317 | 25 | 15 | 10 |

For the strict 62-input test, 19 cases lacked a measurement, 151 were
outside the training ranges and 122 fell below the 0.50 score threshold.
These checks withheld 292 cases. The raw first-choice measure still
includes those cases, with training-fold medians used for missing values.
In 104 cases the true class was absent from that fold's training rows.
Those cases contributed five wrong suggestions. Even when the class was
present, only 65 of 213 first choices were correct.

This stress test uses shared deployment telemetry. A target can still
contribute to aggregate measurements when another service fails. The
stricter split also leaves fewer training cases. Results do not establish
performance on an independent deployment. Prioritize new, verified cases
for I/O, DNS and JVM faults on several services before model promotion.

### Additional signals for missed fault types

Run `python -m ml.compare_extra_signals` from the repository root with the
prepared benchmark. This offline experiment keeps the same 397 V2 cases,
17 held-out days, class weights, random seed and 200 trees. All 397
request-only predictions reproduced the earlier external V2 comparison.
The experiment excludes local training. It scores raw first choices
before any abstention check. See `ml/outputs/extra_signals.json`.

| Inputs | First choices correct | Accuracy | Macro-F1 | Disk fill | JVM exception | Pod kill |
|---|---:|---:|---:|---:|---:|---:|
| 46 request features | 151/397 | 38.04% | 0.3479 | 0/21 | 0/13 | 0/15 |
| 51 including filesystem usage | 168/397 | 42.32% | 0.3782 | 20/21 | 0/13 | 0/15 |
| 62 including pod measurements and log count | 219/397 | 55.16% | 0.5240 | 20/21 | 3/13 | 0/15 |

The extra gauges use minimum, maximum, mean, standard deviation and delta
over the benchmark window. The largest variant adds pod process counts,
pod server error ratios and total log records. Log count was missing in
21 cases. The imputer learns medians separately inside each training fold.
The 62-input model made four false disk-fill predictions, one false JVM
exception prediction and two false pod-kill predictions.

These exploratory features were selected after inspecting earlier errors
on these days. Validate on fresh days and confirm metric scope before
deployment. The existing API still uses its original request profiles.
For pod termination, prioritize independent lifecycle events and restart
history. A change in process count alone did not resolve that category.

### Classifier comparison

Run `python -m ml.compare_multisource --algorithms` with the same frozen
inputs as the multi-source pilot. See [results by fault type](ALGORITHM_COMPARISON.md).
The individual predictions and counts are in `ml/outputs/algorithm_comparison.json`.

### Multi-source training pilot

Run `python -m ml.compare_multisource` from the repository root after
preparing the paired lab summary and frozen V2 vectors described below.
Keep each run's ablation JSON for the eligibility checks. The command
writes `ml/outputs/multisource_comparison.json` and leaves the API unchanged.

Both random forests use the same 46 measurements, class weighting, seed,
200 trees and minimum score of 0.50. Each fold learns feature bounds only
from its training rows. Run IDs, days and injected causes stay out of X.
The lab simulates delivery delay at the receiver, so the network delay
label is a proxy. No real network failure was independently confirmed.

| Held-out data | Training data | Raw correct | Correct / issued | Coverage |
|---|---|---:|---:|---:|
| One lab pair at a time | 397 benchmark rows | 4/8 | 0/0 | 0% |
| One lab pair at a time | 397 benchmark rows and six other local cases | 8/8 | 4/4 | 50% |
| One benchmark day at a time | Other days | 151/397 | 64/74 | 18.64% |
| One benchmark day at a time | Other days and all eight local cases | 152/397 | 65/75 | 18.89% |

Raw first choices include withheld decisions. Accuracy among zero issued
suggestions is undefined. The mixed model issued three delay suggestions
and one code error suggestion. Four local cases fell outside training
ranges. Benchmark macro-F1 fell from 0.3479 to 0.3377.

The same application generated all four pairs. A one-split decision tree
using only peak server error fraction separated all eight cases when
restricted to those two known scenarios. This exploratory control shows
how easy that distinction is. Test on independent workloads with similar
symptoms from different causes before promoting any model.

### V2 peak latency experiment

Save the local summary below as `ml/outputs/request_lab_summary.json`
in UTF-8. Run `python -m ml.compare_max_latency --export-ports 55432` with
the local database ports containing those runs. Omit `--export-ports` to
reuse saved vectors. See `ml/outputs/max_latency_comparison.json`.

Across 397 benchmark cases split by 17 days, the ratio of average minute
maximum to average minute mean latency ranged from 4.64 to 767.10.
The eight lab cases ranged from 1.94 to 3.53.

| V2 experiment | Inputs | First choice accuracy | Macro-F1 | Correct / issued |
|---|---:|---:|---:|---:|
| Original | 46 | 38.04% | 0.3479 | 64 / 74 |
| Scale peaks by their own mean | 45 | 35.52% | 0.3178 | 54 / 65 |
| Remove peak summaries | 40 | 33.25% | 0.2919 | 47 / 64 |

Both variants moved two local cases past the range check. Neither reached
the minimum model score. The other six still had out-of-range request,
response or error measurements. These eight cases motivated the experiment
and cannot serve as an independent test of a future model.

### Compare multiple local runs

Run `python -m ml.evaluate_request_lab <run-id> --without-response` for each
pair using its original database. Then run
`python -m ml.summarize_request_lab <first-run-id> <second-run-id>` to
read the saved JSON reports offline. Append more run IDs as needed.
Re-evaluate older reports that lack duration or polling information.
The summary rejects duplicate runs, incomplete pairs, timing failures and
mixed model versions. Labels and incident IDs can repeat across databases.
Each run ID identifies one pair.

Coverage uses all eligible injections, including missed detections and
windows with insufficient evidence. Accuracy among suggestions is undefined
when none were issued. A rule identifying a symptom does not count as a
correct ML prediction. A feature can exceed its training range alongside
other features, so the per-feature counts can sum to more than the number
of withheld predictions.

#### Local comparison on 2026-12-24

Four paired runs covered eight controlled injections on two loopback
workloads. The rule detected and resolved all eight. Median detection took
5.01 seconds. Median resolution came 25.03 seconds after fault removal.
These counts measure injected faults only. Two extra startup alerts occurred
in the first variable-load run. Historical request evidence was usable for
four cases. The other four lacked sufficient history or had overlapping
alerts. Two additional pairs were excluded because of interrupted collection.

All three models issued zero rankings. Accuracy among issued rankings is
undefined. For V2, the five-minute average of the minute maxima divided
by mean latency (`max_latency_seconds.mean`) was outside the training
range in all eight cases. Verify the benchmark's aggregation and traffic
volume against the local gauges before changing the model. Removing
response-rate inputs still yielded two low scores and two out-of-range
cases among the four with a valid reference.

Reproduce the comparison from the saved reports in `ml/outputs`.

```powershell
python -m ml.summarize_request_lab addce733-3403-4180-8ff4-8f6ff0d96adc a9e2e24f-ad49-46f4-9117-7dfcdae2b5a3 e6e58720-5412-477a-902b-90f9df7e6b8b 206e2876-c7b0-47d0-a134-a735fa8728f7
```
