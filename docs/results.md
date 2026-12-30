# AIOps implementation and results

**FYP-1 snapshot · 29 December 2026**

AIOps answers three separate questions. Has a service failed a check? Which
probable cause fits the available evidence? Has a batch stage changed compared
with its own history? Each question needs a different test.

In the [recorded demo](defense/incident-replay.html), incident 166 shows
why that distinction matters. Request time rose to 72.4 ms and database
time to 35.4 ms. AIOps suggested database delay. The experiment runner
independently confirmed a SQLite lock. In incident 168, failed requests
peaked at 20.75%. The failures were real, but the HTTP responses did not
explain them. AIOps withheld a cause. The runner had simulated a full queue.

## What we built

```mermaid
flowchart TD
    A["Connected service, e.g. Sentinel"] -->|Health, Prometheus, events| B["Collector"]
    A -->|OTLP logs, metrics, traces| C["FastAPI receiver"]
    B --> D["PostgreSQL telemetry"]
    C --> D
    D --> E["Rule checks and incident history"]
    E --> F["Diagnosis API"]
    D --> G["Optional HTTP and pipeline analysis"]
    G --> H["Versioned advisory results"]
    H --> F
    F --> I["DevOps reviews evidence, risk and recommended action"]
    J["Controlled injections"] --> K["Separate fault labels"]
    K --> L["Offline evaluation"]
    H --> L
    E --> L
```

At midterm the main path was collection, storage, rule detection and recovery.
The next phase added controlled fault experiments, external benchmarking,
application-specific validation, model comparisons and optional advisory
results. The platform has no automatic remediation step.

| Problem | Solution | How we checked it |
| --- | --- | --- |
| A counter stays at 1 through many polls | Use increases over a window and track resets | Controlled counter increments and restart cases |
| An endpoint may be unreachable while the app is running | Preserve health and scrape results separately, then store recovery | Controlled unhealthy target with a working metrics endpoint |
| A real incident often has no verified cause | Inject faults only into isolated workloads and record the run, target and time in `fault_labels` | Compare each prediction to the independently recorded injection |
| Related windows can leak into training | Keep overlapping groups and paired windows together, hold out entire runs or dates | Evaluate on observations excluded from fitting |
| A model can assign a familiar cause to a new failure | Check feature ranges, score, data quality and supporting measurements | Test unfamiliar causes, healthy windows and additional workloads |
| Repeated polls inflate the apparent sample count | Reconstruct completed stages using process identity and counters | 2,712 Sentinel readings yielded 26 distinct stage completions in the first backfill |

See the [telemetry contract](telemetry-contract.md), [scenario instructions](../scenarios/README.md)
and [design history](decision-log.md).

## Datasets and why we used each one

| Source | Observations | Purpose |
| --- | --- | --- |
| Initial AIOps fault lab | 15 pilot windows, five per scenario | Check availability, counter and OTLP log detection and reset handling. Too few independent runs for a broad classifier. |
| [AgenticOpsEval AIOps Challenge 2025](https://www.aiops.cn/gitlab/aiops-live-benchmark/agenticopseval/-/tree/main/AIOps2025) | 400 labeled injections, 18 fault types, 17 labeled dates | Study supervised diagnosis across metrics, logs and traces with known causes. The dataset carries [CC BY-NC 4.0](https://creativecommons.org/licenses/by-nc/4.0/) terms. |
| Mixed training pilot | 397 eligible benchmark cases and eight local HTTP cases | Test whether adding compatible examples improves transfer. This experiment stayed offline. |
| Local inventory and shipping lab | 18 runs × eight faults, paired with 144 healthy windows | Train and test a selective HTTP classifier using measurements available at diagnosis time. |
| Search and CSV export | Four and five faults respectively, plus one healthy control each | Test the fitted approach on additional workloads excluded from fitting. Both share the lab infrastructure. |
| SQLite, gzip and JSON workloads | 432 executions in the extended comparison, including 240 held-out tests | Compare delay and reduced-output detection with known outcomes. |
| Sentinel | Observed pipeline telemetry from a connected app | Check collection and history readiness. No verified per-stage cause labels were available for a production accuracy estimate. |

The local HTTP model and the full benchmark model use different feature
definitions. We trained them separately. We used multiple sources together
only in a pilot where the measurements could be aligned.

## External benchmark and transfer

We checked archive dates and checksums, then summarized five minutes after
each known injection. All 400 cases had metrics, 379 had logs and 357 had
traces. We removed 64 cumulative-counter summaries from 844 columns. We kept
IDs, annotated evidence, end times and labels outside the model inputs.
Each validation fold fitted preprocessing on 16 dates and evaluated the
remaining date. Every date served as the test set once.

| Fault-type model | First choice correct | Macro-F1 |
| --- | ---: | ---: |
| Majority baseline | 11.25% | 0.0112 |
| Shallow decision tree | 29.00% | 0.1859 |
| Random Forest, 780 inputs | 292/400 (73.00%) | 0.6902 |
| Three request gauges, 16 inputs | 115/397 (28.97%) | 0.2522 |
| Eight request gauges, 46 inputs | 151/397 (38.04%) | 0.3479 |
| Additional infrastructure and log measurements, 62 inputs | 219/397 (55.16%) | 0.5240 |

The full forest also classified the affected **scope** as service, pod or
node correctly in 336/400 cases (84%). It recognized only one of 15 pod
terminations. Scope alone cannot identify a specific failing instance.

**Why Random Forest?** A forest combines trees that can learn interactions
such as slow requests together with high database time. It led the simple
baselines above. In the [four-way mixed training comparison](../ml/ALGORITHM_COMPARISON.md),
the forest achieved 38.29% first-choice accuracy against 27.71% for logistic
regression, 18.14% for a tree and 11.34% for the majority baseline.
The mixed forest's macro-F1 of 0.3377 was below the external-only 0.3479.
We kept mixed training experimental.

**What failed to transfer?** The 46-input model issued 74 suggestions,
64 correct. That gives **86.49% accuracy among suggestions** at **18.64%
coverage**. In 144 local trials, 141 cases fell outside the learned ranges
and three had inconclusive scores. The model withheld all 144. This change
in the distribution of inputs is called domain shift.

A stricter comparison on the same 317 cases exposed another limitation.
The 62-input model got 150 first choices right when holding out dates and
65 right when also excluding the named targets from training. Of 25 issued
suggestions in the stricter test, 15 were correct. We kept this model
offline. [Benchmark results](../ml/AIOPS2025_RESULTS.md) and
[feature experiments](../ml/README.md) include the smaller input sets,
baseline normalization and feature removal tests.

## Local HTTP diagnosis

The local model uses the incident detection timestamp available to AIOps.
A three-minute baseline ends one minute before detection. The first two
incident minutes supply measurements and the smaller change across them
represents a sustained symptom. The worker waits five minutes for the full
comparison. Missing data, resets and contaminated baselines can disqualify
a window.

The 11 inputs describe latency, errors, HTTP 4xx and 5xx responses, CPU and
database time shares, dependency errors, buffer use and three per-request
counter changes. Each fold excluded the test run and test handler. After
evaluation, we fitted an 80-tree Random Forest with balanced class weights
on 288 windows. These included 144 healthy cases, 18 cases for each of
seven supported causes and 18 delivery-delay cases labeled insufficient
evidence. The classifier can withhold a cause for out-of-range features
or a top score below 0.50.

| Method on 144 injected faults | Correct causes | Wrong causes | Withheld | Coverage |
| --- | ---: | ---: | ---: | ---: |
| Original rules | 122 | 0 | 22 | 84.72% |
| Selective forest | 117 | 0 | 27 | 81.25% |
| Expanded timing rules | 126 | 0 | 18 | 87.50% |
| Hybrid | 126 | 0 | 18 | 87.50% |

The forest classified all 144 paired healthy controls as healthy. On search
and CSV export, the detector found all nine injected incidents. The hybrid
and expanded rules each identified five causes and withheld four. Neither
healthy control raised an incident. The expanded rule was informed by the
lab cases. Fresh independent tests are needed to establish an ML advantage.

**Calibration.** Grouped sigmoid calibration improved the multiclass Brier
score from 0.01259 to 0.00638. Log loss worsened from 0.05571 to 0.07027
and expected calibration error rose from 0.05061 to 0.06741. Lower is
better on all three. We kept calibration offline. A model score does not
estimate the probability of user harm.

The [request advisory](../ml/ADVISORY.md) stores versioned comparisons in
`ml_predictions`. The [shadow preview](../README.md#preview-hybrid-diagnosis-in-shadow-mode)
runs a separate frozen comparison. Neither updates the incident status.

## Pipeline anomalies and Sentinel

A pipeline has completed stages and record counts. HTTP request features
do not describe this work well. Isolation Forest looks for unusual
combinations without needing cause labels. Median absolute deviation (MAD)
measures how far a run is from its typical behavior using a robust scale.
The comparison focuses on longer duration or lower output. Each stage
needs 16 previous successful completions for the standard advisory
comparisons and 64 for calibrated MAD. The initial Sentinel backfill
had insufficient history for an eligible ML decision.

The extended experiment used 32 reference, 32 calibration and 80 test runs
per workload. The test set contained 48 delays, 48 severe reductions, 48
moderate reductions and 96 healthy controls.

| Method | Faults flagged / 144 | False alerts / 96 | F1 |
| --- | ---: | ---: | ---: |
| Rules | 96 | 9 | 0.771 |
| Isolation Forest | 107 | 17 | 0.799 |
| MAD | 103 | 1 | 0.831 |
| Calibrated MAD | 112 | 10 | 0.842 |
| Directional Isolation Forest | 59 | 0 | 0.581 |
| MAD with directional forest support | 112 | 1 | 0.872 |

The combination caught 112 faults, missed 32 and raised one false alert.
Precision was 112/113 (99.12%) and recall was 112/144 (77.78%). All 16
moderate detections came from gzip. In the earlier comparison, it raised
14 false alerts against two for rules. The combination stays offline.
[Pipeline methodology](../ml/PIPELINE.md) explains which comparisons the
worker records and how to check history.

## How to verify the work

1. **Without a database**, read the [aggregate evaluation JSON](final-term/evaluation-summary.json)
   and open the downloaded [interactive replay](defense/incident-replay.html).
   The JSON records the base commit and the working tree evaluated on December 29.
2. **Run the software tests** from the root with Python 3.11.4 or newer in a
   virtual environment. The tests check implementation behavior. Model scores
   come from separate experiments.

   ```powershell
   python -m pip install -r api/requirements.txt -r ml/benchmark-requirements.txt pytest
   python -m pytest tests -q
   ```

3. **Rebuild the benchmark** using the [dataset setup and commands](../ml/README.md#external-benchmark-aiops-challenge-2025).
   The original archives and fitted models stay local.
4. **Run new controlled experiments** using the [lab instructions](../scenarios/README.md).
   Reproducing the exact HTTP evaluation requires the original audited batch,
   its PostgreSQL history and run files. See [training prerequisites](../ml/ADVISORY.md).
   For fresh pipeline tests, use the configured database and run
   `python -m ml.compare_pipeline --extended`. Timings vary by machine and load.
5. **Inspect the API** with the [setup guide](../README.md). The
   [rehearsal commands](defense/RUNBOOK.md) assume an already populated
   demo environment. Recorded incident IDs belong to that environment.

**Reading the scores.** First-choice accuracy counts the highest-ranked
class on every example. Coverage counts cases receiving a specific cause
in selective diagnosis. Precision asks how many alerts were correct.
Recall asks how many faults were found. F1 is their harmonic mean. Macro-F1
averages class-level F1 equally, including uncommon faults. The
[study guide](defense/ML-Study-Guide.md) includes worked examples and a glossary.

Next, collect independent stage histories and test on applications outside
the lab. Compare against the same rules before promoting any model. The
remaining product work includes notifications, acknowledgement, a dashboard,
retrieval of relevant runbooks, cited explanations and human-approved actions.
