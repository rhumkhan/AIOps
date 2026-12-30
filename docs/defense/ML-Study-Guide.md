# What we built and what we can prove

**AIOps is our platform.** Sentinel is one of the applications it watches. The goal is to give a DevOps engineer an early warning, explain what may have caused it, describe the risk to users and suggest the next check. A person decides what to do.

## How to open the presentation

> At midterm we could collect telemetry, store it and detect incidents. Our next question was whether AIOps could explain those incidents reliably on other applications. We built controlled fault experiments, trained classifiers and tested them against rules. We also learned that a data pipeline needs a different model from a web API. Today our platform can show the evidence for a probable cause and say when the evidence is insufficient.

## How to follow the project

| Question | What answers it | Example |
|---|---|---|
| Is something wrong? | Health, counter and log rules | Requests are failing. |
| Where is time being spent? | Timings and operational metrics | Database time rose along with request time. |
| Which known cause fits? | Supervised Random Forest and evidence checks | Database delay is plausible. |
| Is this run unusual? | Isolation Forest and median-based comparisons | A stage returned far fewer records. |
| What should we investigate? | Evidence-linked guidance | Inspect slow queries, locks or source failures. |

## Three results worth remembering

1. **73%** was fault-type accuracy on a specific external benchmark.
2. **87.5%** was coverage on local HTTP faults. The hybrid and expanded rules each issued 126 correct suggestions out of 144 cases. They withheld 18.
3. **26** was the number of distinct Sentinel stage completions at the first backfill. Repeated scrapes did not provide thousands of training examples.

These numbers answer different questions. There is no single measured accuracy for every connected application.

---

# From Docker to an incident

## The work we had at midterm

Docker packages software with its dependencies. Compose starts the cooperating containers. PostgreSQL stores the evidence, the collector polls services, and FastAPI exposes the stored incidents. The service registry is YAML so a new application's names and endpoints can be mapped without importing its source code.

**Pull path.** The collector reads Sentinel's health JSON and Prometheus-format metrics every 30 seconds. A metric is a number measured over time. A gauge can rise or fall. A counter accumulates events and can reset when a process restarts. Labels distinguish series such as different data sources.

**Push path.** An instrumented application or forwarder can send OpenTelemetry Protocol (OTLP) batches to the API on port 4318. A log describes an event. A trace connects timed operations called spans across a request. The API retains raw OTLP batches and normalizes log records. A supported endpoint alone does not establish that a particular service has sent traces.

## How rules work

| Signal | How AIOps uses it |
|---|---|
| Availability | A failed health check or scrape opens an investigation. A broken monitoring path can look like a service outage. |
| Operational errors | Sentinel's configured rule checks for an increase above zero over five minutes. A counter stuck at 1 does not imply another error each time we poll. |
| Logs | Three or more ERROR or FATAL entries in five minutes meet Sentinel's configured threshold. |
| Request violations | A reviewed application can report failed or slow requests. The detector opens an incident and subsequent diagnosis examines a longer window. |

**Detection versus recovery.** The incident stores the time of detection, severity, supporting evidence and status. When the recovery condition is met, the incident can resolve while its evidence remains available. A successful scrape confirms collection at that instant. It cannot establish that every user operation succeeded.

---

# Where the data lives

A database migration is a versioned SQL change. It lets an existing installation gain new tables or columns without recreating its stored telemetry. We added separate storage for labels, features and predictions to keep the source evidence available for repeatable experiments.

| PostgreSQL table | What it stores and why |
|---|---|
| services | Registered application identity and last observed state. |
| metrics | Numeric readings, labels and collection time. |
| logs | Searchable events with severity, message and timestamps. |
| otel_payloads | Original OpenTelemetry batches for later processing. |
| incidents | Problems detected by the platform, supporting evidence and recovery. |
| fault_labels | Which fault a controlled experiment introduced, when and where. |
| ml_feature_windows | Earlier derived feature vectors linked to controlled runs. |
| ml_request_evaluations | The first recorded evaluation of a labelled request case. |
| ml_predictions | Versioned HTTP advisory decisions, including abstentions. |
| ml_pipeline_progress | The last processed poll and counters used to recognize a new completion. |
| ml_pipeline_windows | A distinct completed stage and its measurements. |
| ml_pipeline_predictions | The stage assessment recorded against that observation. |

## Why the labels matter

Imagine a service took five seconds to respond. The symptom alone cannot distinguish a lock from a busy CPU. A controlled runner can intentionally hold a database lock and record the intervention. This gives us independent **ground truth** to check a diagnosis against.

We joined telemetry to the experiment by service, run, incident and time. The model receives numeric measurements. We keep the answer, service name and identifiers outside its feature matrix. That prevents the model from simply recognizing the test fixture.

---

# Why we used an external dataset

Our first local dataset had 15 examples across three controlled fault categories. Some shared a run, and one window included a counter reset. This was enough to test the feature builder. It was too small to justify broad claims about fault diagnosis.

We used the **AIOps Challenge 2025** benchmark from AgenticOpsEval for a larger supervised experiment. The 400 labelled incidents covered 18 fault types across 17 dates. All 400 had metrics, 379 had logs, 357 had traces and 355 had all three.

## What went into training

We summarized five minutes of telemetry following each supplied fault start. Of 844 numeric columns, we excluded 64 cumulative-counter summaries and kept 780 features. Where imputation was needed, we fitted it using training days only.

We trained on 16 dates and tested on the remaining date, repeating for all 17 dates. This is **leave-one-group-out cross-validation**. Here, a group is a date. Testing whole dates reduces leakage from adjacent and correlated readings.

| Fault-type model | Accuracy | Balanced accuracy | Macro-F1 |
|---|---:|---:|---:|
| Always choose the most frequent class | 11.25% | 5.56% | 0.0112 |
| Shallow decision tree | 29.00% | 21.93% | 0.1859 |
| Random Forest | 73.00% | 69.75% | 0.6902 |

The forest correctly classified 292 of 400 faults. In a separate task, it predicted the affected scope in 336 of 400 cases, or 84%. Scope means the level of infrastructure affected, such as a service, pod or node. It does not identify the individual machine.

**Why the result is limited.** The benchmark supplies the fault start and rich infrastructure measurements. A live service may provide much less. The benchmark measures classification after a known event.

---

# Why a good benchmark model struggled

A service connected to AIOps rarely provides all 780 measurements. We tested portable request profiles. The first used request rate, latency and error fraction. The second added response rate, timeout rate, maximum latency and separate client and server error fractions.

Five one-minute observations were available for 397 cases. We summarized minimum, maximum, first, last and standard deviation, plus selected means. Scaling latency and traffic by their own average values makes comparisons less dependent on application size.

| Experiment | First choices correct | Issued | Correct among issued |
|---|---:|---:|---:|
| V1, 16 inputs | 115/397 (28.97%) | 59 | 36/59 |
| V2, 46 inputs | 151/397 (38.04%) | 74 | 64/74 |
| 62 inputs, held-out dates | 150/317 | 59 | 51/59 |
| 62 inputs, held-out dates and targets | 65/317 | 25 | 15/25 |

**The accuracy trap.** V2 was right on 64/74 issued suggestions, or 86.49%, while covering only 74/397 cases, or 18.64%. The other 323 received no suggestion. The stricter 62-input experiment illustrates why testing on unfamiliar targets matters.

## Domain shift

The external model saw Kubernetes workloads with different traffic, infrastructure and latency patterns. In our 144 local trials, 141 V2 inputs were outside learned ranges. The other three had inconclusive scores. A high score on familiar examples did not transfer to these applications.

We explored mixed-source training with compatible benchmark and local features. Four out of eight early local cases received correct suggestions. Benchmark macro-F1 declined from 0.3479 to 0.3377. We retained separate experiments and built a local classifier. The current system does not pool every data source into one forest.

---

# Our local dataset and its 11 inputs

We rotated eight fault types across inventory and shipping handlers over 18 controlled runs. Each run produced eight fault observations, giving 144 faults. For every fault we also extracted a healthy comparison from the same service before detection. The resulting dataset contains **288 rows and 11 numeric input columns**.

| Feature | Meaning |
|---|---|
| latency_change | Positive rise in request time divided by the current request time. |
| error_change | Increase in the fraction of all requests that failed. |
| server_error_change | Increase in HTTP 5xx errors. |
| client_error_change | Increase in HTTP 4xx errors. |
| database_share | Extra database time divided by current request time. |
| cpu_share | Extra time spent executing handler code on the CPU, divided by request time. |
| dependency_error_change | Increase in failures from other services. |
| buffer_change | Increase in the fraction of available buffer space used. |
| worker restarts per request | Counter increase divided by estimated requests in the minute. |
| storage write failures per request | Failed writes relative to the amount of traffic. |
| handler exceptions per request | Code exceptions relative to traffic. |

## From a measurement to a row

Use detection as time zero. Take three healthy minute samples from four to one minutes before detection. Leave the final minute as a guard against an emerging problem. The last clean minute supplies the fault reference. Compare it with each of the first two minutes following detection. Keep the smaller change in each feature so a single spike does not dominate.

For example, if latency rises from 100 to 500 ms and database time from 30 to 430 ms in both minutes, both latency change and database share equal 400/500 or 0.8. These are illustrative values. The wider five-minute window supports the rule comparison.

X is the numeric matrix in features.csv. Y is the target column in targets.csv. Match them by row order, starting at index zero.

---

# Why Random Forest for known faults?

A **decision tree** divides examples by asking questions about their features. A branch could ask whether server errors rose, then check whether handler exceptions also rose. A single tree can become overly sensitive to the training examples.

A **Random Forest** fits many trees using resampled rows and random subsets of features. In our classifier, their class scores are averaged. Different trees can learn different combinations. This is useful when the same latency symptom could reflect a slow database, CPU work or a dependency.

## Why this choice suited our data

- We had small, structured tables with numerical features. Trees handle nonlinear relationships and interactions without requiring a neural network or a GPU.
- In the external comparison, the forest achieved 73% fault-type accuracy. A shallow tree achieved 29%. The local selection still needed its own test.
- We tested other models too. In an earlier 56-input local experiment, logistic regression issued 79 correct suggestions and the forest issued 73. A 10-input operational forest issued 121 but later suggested delivery delay for unfamiliar search cases and a healthy example. Narrow training success can be misleading.

## How we limited unreliable answers

Our local classifier uses **80 trees** and balanced class weights. Class weighting increases the contribution of underrepresented targets. The 288 targets contain 144 healthy examples, 18 examples for each of seven directly supported causes and 18 insufficient-evidence examples.

The seven causes are handler CPU work, buffer pressure, database delay, upstream HTTP failure, code error, storage quota and worker restart. Simulated delivery delay maps to insufficient evidence because the available signals cannot isolate the network path.

The model can also abstain if its highest score is below 0.50 or an input lies outside the training range. These checks cannot guarantee correctness. A class score of 0.80 is not a verified 80% chance that a real incident has that cause.

---

# What hybrid diagnosis achieved

**Hybrid** means the platform compares measurements, explicit rules and ML suggestions. A direct, unambiguous operational signal can support a rule-only investigation. Conflicting model evidence is recorded. For weaker timing evidence, the hybrid requires the model to agree before suggesting a cause. Competing signals can lead to abstention.

## How we tested fairly

Each fold withheld an entire run and an application handler. Its test examples came from their intersection. The training set excluded both. The healthy and faulty halves of a pair stayed together. This is stricter than randomly splitting the 288 rows.

| Local method | Correct causes | Wrong | Withheld | Coverage |
|---|---:|---:|---:|---:|
| Original rules | 122 | 0 | 22 | 84.72% |
| Selective Random Forest | 117 | 0 | 27 | 81.25% |
| Expanded rules | 126 | 0 | 18 | 87.50% |
| Hybrid | 126 | 0 | 18 | 87.50% |

The forest correctly classified all 144 paired healthy windows. It issued 117 correct suggestions out of 126 directly supported fault cases and withheld nine. It also withheld all 18 unsupported delivery-delay cases. All 126 cases tested with their true class deliberately excluded from training were withheld in the separate exclusion test.

**Why compare with expanded rules?** We improved the timing logic after inspecting the original cases. Testing the same logic without ML recovered the same four additional causes. We cannot credit those gains to ML alone.

## Two other controlled applications

Search had four faults. The hybrid issued two correct causes and withheld two. CSV export had five faults. It issued three correct causes and withheld two. Expanded rules tied the hybrid in both. Neither healthy control triggered an alert. The additional workloads stayed outside fitting but shared our laboratory infrastructure.

---

# Walk the panel through three incidents

## Incident 166  /  enough evidence

The CSV export service slowed down. Mean request duration peaked at about 72.4 ms while the database measurement reached 35.4 ms. The timing evidence and local model both supported a probable database slowdown.

The independent runner recorded a SQLite lock. This verifies the fault we injected. The model localized the symptom to database time. Identifying the specific lock required the experimental record.

**Operator response.** Review slow queries, lock waits and connection usage. If the delay persists, users may wait longer or encounter timeouts. Detection took 5.03 seconds. Recovery was recorded 20.14 seconds after removal. The five-minute advisory window is a separate wait.

## Incident 168  /  insufficient evidence

Failed requests reached 20.75%. The service returned HTTP 503, with no matching code-exception signal. The original shadow model's highest score was 0.2125. It fell below the 0.50 cutoff. AIOps recorded the incident and withheld a specific cause. The runner later confirmed a simulated full queue.

## Incident 35  /  real Sentinel telemetry

The operational error counter increased on 29 December. The five-minute context included an ACLED fetch stage that failed after about 609.93 seconds. The World Bank stage reported a fetch error but completed with 416 records. These observations justify checking retrieval errors and retries. They cannot establish which external system or connection was responsible.

**What the panel should hear.** The first two records are controlled replays on port 8016. The third is an observation from the monitored service on port 8000. Its rules supplied the evidence. There were too few previous stage completions for a trustworthy ML classification.

---

# Why Sentinel needs a different approach

A web request might reasonably take 100 ms. A large data retrieval job may legitimately run for several minutes. Treating those time scales as interchangeable could create misleading alerts.

Sentinel reports stage completion counts, cumulative durations, fetch outcomes, fallback use and the last record count. We map these signals in the registry and compare each stage with its **own prior successful completions**. The HTTP classifier requires different data.

## From 2,712 readings to 26 observations

The initial database had 2,712 stage-duration count readings. The collector repeatedly saw the same completed stage. We identified each completion by the service, process instance, stage and counter ordinal. That yielded 26 distinct observations from seven instances with completed stages. Three had failed.

An unchanged count adds no new example. If a counter jumps by more than one, a combined duration cannot be split reliably. A restart requires a new process identity. We preserve missing output counts as unknown. A recovered fetch can still leave an error count or fallback signal.

## When can a stage be scored?

| Earlier successful completions | Interpretation |
|---|---|
| 0 to 3 | Keep direct evidence such as failures and fallback events. |
| 4 to 15 | Compare duration and output with earlier medians. A forest score can be previewed when features vary. ML classification remains withheld. |
| 16 to 63 | Original Isolation Forest and ordinary MAD can issue advisory comparisons if their inputs are usable. |
| 64 or more | The separate calibrated MAD comparison can use 32 reference and 32 calibration observations. |

At the 29 December check, AIOps had 30 stage observations. ACLED and World Bank had six successful completions each. Each needed ten more to fill the minimum of 16, followed by a new observation to assess. These are provisional settings. Simply polling more frequently cannot create independent jobs.

---

# Isolation Forest and MAD in plain English

**Isolation Forest** is an unsupervised model. It can learn from numerical observations without a verified cause for every row. Its trees repeatedly select a feature and a random split. Points that are easy to separate typically require fewer splits. We use the negative of the scikit-learn score so a higher value means a more unusual point.

The current original forest uses 100 trees and up to 64 prior successful executions. Its provisional cutoff is 0.60. An anomaly score is neither a fault probability nor an identification of the root cause.

## What MAD measures

The **median** is the middle value after sorting. **Median absolute deviation** is the median of the distances from that middle value. One extreme observation usually moves the median much less than the mean.

Suppose five earlier durations are 9, 10, 10, 11 and 12 seconds. The median is 10. Their absolute distances are 1, 0, 0, 1 and 2. Their median is 1 second. A new observation of 16 seconds is six seconds slower than typical.

1. Set the scale to the larger of 1.4826 × MAD and 5% of the median. The factor makes MAD comparable to standard deviation under a normal distribution. The floor limits exaggerated scores when history barely changes.
2. Divide the adverse change by the scale. In this illustration, 6 / 1.4826 gives about 4.05, above the ordinary threshold of 3.5. Five samples only illustrate the arithmetic. The deployed minimum is 16.
3. Check a rise in duration or a fall in output volume. A faster stage and an increase in records do not trigger those specific risk checks.

**Calibration for measurements.** We use the first 32 observations to define normal variation and the next 32 to estimate the 95th percentile of adverse changes. A flag also requires a score above 3.5 and a change exceeding a 50% duration rise or a 25% record reduction. Each metric is evaluated separately.

---

# Experiment one  /  finding missed faults

We compared approaches on actual local SQLite batch writes, gzip compression with decompression and JSON serialization with parsing. The lab generated controlled inputs and measured elapsed time. It stored measurements separately from fault labels in temporary PostgreSQL tables and rolled the transaction back.

## What problem were we trying to fix?

The original two-workload pilot had 32 faults and 32 controls. Isolation Forest flagged 24 faults and seven controls. It missed all eight partial SQLite outputs. The rules flagged all 32 faults and one control. We needed a detector sensitive to unusually low output even if execution was fast.

For the next experiment we ran **384 executions**. Each workload had 32 reference runs, 32 further healthy runs for calibration and 64 held-out tests. For the original forest and rules, all 64 earlier runs were available. Test cases never entered another test's reference.

| Method | Faults flagged / 96 | False alerts / 96 | Missed faults |
|---|---:|---:|---:|
| Original rules | 96 | 2 | 0 |
| Original Isolation Forest | 94 | 19 | 2 |
| Ordinary MAD | 96 | 12 | 0 |
| Directional forest | 38 | 14 | 58 |
| MAD with forest support | 96 | 14 | 0 |

Each workload included 16 delays of 50 ms, 16 cases with input reduced to one quarter, and 32 controls. A reduced input simulates unexpectedly low output. It does not prove a job lost records internally.

The directional forest focused on slower duration and lower output. The score for every SQLite quarter-output test was about 0.565, below 0.60. Extreme points beyond the observed range can share the same paths through a tree. A large real-world change need not produce a proportionally larger forest score.

**Decision.** We kept the rules. Ordinary MAD caught all 48 quarter-output examples. The directional forest alone missed all 48, so it stayed experimental.

---

# Experiment two  /  smaller reductions

What happens when output drops by about 35%? A rule requiring output below half the usual volume can miss it. We fixed a separate MAD cutoff for each measurement and repeated testing on fresh executions using new seeds.

We ran **432 executions**. Each of the three workloads had 32 reference runs, 32 calibration runs, 32 test controls and 48 test faults. The 240 held-out tests contained 48 delays, 48 quarter-output cases, 48 moderate reductions and 96 controls.

| Method | Found / 144 | False alerts / 96 | Moderate / 48 | F1 |
|---|---:|---:|---:|---:|
| Rules | 96 | 9 | 0 | 0.771 |
| Original forest | 107 | 17 | 27 | 0.799 |
| Ordinary MAD | 103 | 1 | 7 | 0.831 |
| Directional forest | 59 | 0 | 16 | 0.581 |
| MAD with forest support | 112 | 1 | 16 | 0.872 |
| Per-measurement MAD | 112 | 10 | 16 | 0.842 |
| Rules or per-measurement MAD | 112 | 10 | 16 | 0.842 |
| Rules or MAD confirmed by original forest | 107 | 10 | 11 | 0.820 |

**Most promising experimental result.** MAD with forest support flagged a change if it was at least 3.5 robust scale units, or if the directional forest flagged it and the change reached 2.5 units. It caught all 96 strong failures plus 16 moderate cases, with one false alert.

**Important limitation.** All 16 moderate catches for that method came from gzip. It missed every moderate case in SQLite and JSON. In the first experiment it produced 14 false alerts. We kept it offline. Per-measurement MAD caught six moderate cases in SQLite, seven in gzip and three in JSON, but raised ten false alerts.

The methods score the same test runs within a table. Across tables, workloads and timing differ. Never treat a change between tables as a measured improvement on identical data.

---

# Reading the numbers correctly

For the best experimental F1 in the second test, the detector had these outcomes. This table is a **confusion matrix**.

| Actual state | Flagged unusual | No flag | Total |
|---|---:|---:|---:|
| Injected fault | 112 true positives | 32 false negatives | 144 |
| Healthy control | 1 false positive | 95 true negatives | 96 |

- **Precision** asks how often a flag was right. 112 / 113 = 99.12%.
- **Recall** asks how many actual faults were caught. 112 / 144 = 77.78%.
- **F1** balances precision and recall using their harmonic mean. Twice the true positives divided by twice the true positives plus false positives and false negatives gives 224 / 257 = 0.872.
- **False-positive rate** is the fraction of healthy runs flagged. 1 / 96 = 1.04%.
- **Accuracy** counts both correct flags and correct quiet periods. 207 / 240 = 86.25% for this single controlled test.
- **Coverage** is the fraction of eligible cases receiving a decision. For selective diagnosis we count specific causes issued. For binary anomaly tests both a flag and a decision to stay quiet count. All 240 received a decision.

## Why these numbers cannot be swapped

The pipeline experiment asks “Did something unusual happen?” The HTTP classifier asks “Which known cause explains this incident?” A model can detect trouble while being unable to identify a cause. In the local HTTP comparison the hybrid issued 126 correct causes and withheld 18. Its 87.5% is coverage.

**Balanced accuracy** averages recall over classes. **Macro-F1** averages each class's F1 equally. **Class imbalance** means the classes occur at different rates. A model that always predicts the common class can look good on ordinary accuracy while missing rare incidents. The mix of injected faults in our tests is different from everyday production traffic.

---

# Scores, confidence and reliability

## Two meanings of calibration

**Probability calibration** checks whether confidence matches how often a predicted class is right. If many predictions receive a score near 0.8, ideally about eight out of ten are correct. We tried sigmoid calibration, which fits an S-shaped mapping on held-out training predictions.

**Anomaly threshold calibration** estimates the cutoff beyond which a measurement or isolation score looks unusual. The cutoff is based on prior observations. It does not turn the score into a probability of failure.

| HTTP experiment on 288 windows | Raw scores | Sigmoid calibration |
|---|---:|---:|
| Multiclass Brier score | 0.01259 | 0.00638 |
| Log loss | 0.05571 | 0.07027 |
| Expected calibration error | 0.05061 | 0.06741 |
| Correct specific causes issued | 117 | 117 |

**Brier score** measures the squared difference between predicted probabilities and the true outcome. For a single binary event that happens, a forecast of 0.8 incurs (0.8 − 1)² = 0.04. Our multiclass version sums squared errors across the nine classes and averages over windows.

**Log loss** penalizes low probability assigned to the true answer. Confident mistakes are expensive. **Expected calibration error (ECE)** groups similar top scores into ten bins and averages the gap between observed accuracy and average confidence, weighted by bin size. Lower is better for all three measures.

**What we decided.** The Brier score improved while log loss and ECE deteriorated. In a rate-limited search example, the incorrect healthy score rose from 0.475 to 0.875. The range check prevented that from becoming an issued cause. We kept sigmoid calibration offline and retained the evidence checks.

---

# Glossary for the defense

| Term | Plain meaning in our project |
|---|---|
| AIOps and DevOps | AI for IT operations helps engineering and operations teams investigate service problems. |
| Observability and telemetry | Observability is the ability to infer system behaviour. Telemetry is the measurements, logs and traces used to do it. |
| API, endpoint and HTTP | An API is a program interface. An endpoint is one address for an operation. HTTP carries the requests and responses. |
| SDK, OTel and OTLP | A software development kit can instrument an app. OpenTelemetry provides instrumentation conventions and tools. OTLP carries telemetry to a receiver. |
| Prometheus scrape | The collector requests a text snapshot from a metrics endpoint. A new scrape may repeat an old value. |
| SQL, PostgreSQL and JSONB | SQL queries our relational database. JSONB stores structured evidence with variable fields. |
| Docker image and container | An image packages code and dependencies. A container is a running instance. A volume preserves data across container recreation. |
| YAML and .env | YAML defines service and metric mappings. Environment variables supply configuration such as connection details. Keep secrets out of Git. |
| Fault, incident and anomaly | A fault is a failure condition. An incident is a recorded problem. An anomaly is an unusual observation that may be harmless. |
| RCA, severity and impact | Root cause analysis investigates why. Severity describes urgency. Impact describes what users might experience. |
| Pipeline, stage and fallback | A pipeline is a sequence of jobs. A stage is one step. Fallback means using an alternative source or result when the primary path struggles. |
| CPU, latency and throughput | CPU time measures computation. Latency measures elapsed waiting time. Throughput measures work completed per unit of time. |
| 4xx, 5xx and 503 | HTTP families associated with client-side and server-side problems. 503 means the service was unavailable to handle a request. |
| OTLP versus OLTP | OTLP is the telemetry protocol. OLTP means online transaction processing, a separate database concept. |

---

# ML terms and practical limitations

| Term | What it means |
|---|---|
| Supervised learning | Learn a relationship between inputs and known targets. Our classifier learns fault classes. |
| Unsupervised learning | Find structure in observations without a cause label for each training example. Isolation Forest scores unusual observations. |
| Feature engineering | Convert raw data into inputs such as a latency change or counter increase per request. |
| Label and ground truth | A label is the expected answer. Verified experimental intervention gives us a defensible source for that answer. |
| Training, validation and testing | Fit model parameters, choose settings using separate data, then estimate performance on examples that did not determine the settings. |
| Fold and holdout | A fold is one evaluation round. A holdout is the part kept away from training in that round. |
| Data leakage | Allowing information from the answer, the future or a related test run to influence training. |
| Generalization and overfitting | Generalization is success on unfamiliar examples. Overfitting means relying too heavily on quirks of the examples already seen. |
| Normalization and imputation | Normalization adjusts scale. Imputation estimates missing values. We reject incomplete live request windows instead of inventing observations. |
| Baseline and threshold | A baseline can mean a service's usual behaviour or the simpler method used for comparison. A threshold is a decision boundary. |
| Ensemble and hyperparameter | An ensemble combines several models. A hyperparameter is a chosen setting such as the number of trees. |
| Percentile | A value at or below which a stated share of observations falls. The 95th percentile represents the high end of the calibration readings. |
| Drift and domain shift | Drift is a change over time. Domain shift occurs when deployment data differ from training data. |
| Abstention and shadow mode | Abstention withholds a claim. Shadow mode lets us compare outputs without changing the operational decision. |
| RAG, LLM and agent | Retrieval-augmented generation retrieves relevant evidence. A large language model can explain it. An agent can coordinate tools under permissions. These are future modules. |

---

# Why we kept several methods

| Method | Why it was useful | What could go wrong |
|---|---|---|
| Threshold rules | Easy to explain. They flag explicit failures even on a new service with little history. | A fixed boundary can miss a smaller, persistent change. |
| Decision tree | A readable comparison model that makes decisions through a sequence of splits. | One tree can memorize particular conditions in the lab. |
| Logistic regression | A simple supervised comparison based on weighted inputs. We standardized each feature inside the training fold. | Some interactions require additional features to express them. |
| Random Forest | Multiple trees can model interactions among timing, error and resource features. | A forest can still suggest a familiar cause for an unfamiliar fault. |
| Isolation Forest | Learns patterns without a root cause label for each stage. | Unusual healthy runs can be flagged. Extreme values can be difficult to distinguish. |
| MAD | A transparent measure of how far a reading is from typical behaviour. | A stable history can make small changes look large. We used a scale floor. |

## Additional terms the panel might ask about

**Standardization** subtracts a training mean and divides by a training standard deviation. **Standard deviation** measures spread around a mean. MAD instead uses distances around the median. A **random seed** controls the repeatable part of an experiment. Operating system scheduling and real elapsed time can still vary.

**A pod** groups running containers in Kubernetes. A **node** is a machine that hosts workloads. **SQLite** is an embedded database. **gzip** compresses data. **JSON** is a text format for exchanging structured data. The three batch workloads test different kinds of processing on one machine.

**An artifact** is a saved model or result. A SHA-256 digest identifies a particular file. The worker checks the reviewed model digest before loading it. Its purpose is to keep an unreviewed artifact from silently replacing the one we evaluated.

---

# Demonstration and panel questions

## Show the evidence in PowerShell

From the prepared project root, run the rehearsal check. Then inspect a stored request decision and the live Sentinel history.

```powershell
.\docs\defense\check.ps1
$base = "http://127.0.0.1:8016/incidents"
$r = Invoke-RestMethod "$base/166/diagnosis?include_advisory=true"
$r.advisory | ConvertTo-Json -Depth 8
$p = Invoke-RestMethod "http://127.0.0.1:8000/services/sentinel/pipeline-anomalies"
$p.history | Format-Table -AutoSize
```

Repeat with incident 168. Use port 8000 and incident 35 for the Sentinel example. The optional advisory is read-only and the original diagnosis remains visible. The request worker records one assessment for each reviewed incident, model digest and policy version.

**Why use a model if the rules are competitive?** We use rules as a measurable baseline. Models can compare multiple signals and expose patterns outside fixed thresholds. The value must be demonstrated on the same cases. Our best HTTP hybrid tied the improved rules. Our pipeline combination still needs independent validation.

**Will it work on any cloud application?** The collector needs authorized network access to the configured endpoints, or the application can send supported telemetry over a protected connection. We then verify names, units, timing and feature compatibility. A new application may initially qualify only for a subset of monitoring.

**What is next?** Collect more independent stage executions and test on applications outside the shared harness. Investigate moderate reductions across different workloads. Then add evidence retrieval and explanations with citations and human approval. Avoid predicting user impact probabilities without outcome data.

## Where to verify the numbers

See ml/AIOPS2025_RESULTS.md, ml/README.md, ml/ADVISORY.md and ml/PIPELINE.md. Local experiment files under ml/outputs include detection_time/evaluation.json, selective_request_v1_calibration.json, pipeline_comparison_v2.json and pipeline_extended_v3.json. The approved models and experiment outputs remain local.
