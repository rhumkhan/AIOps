# AIOps2025 offline diagnosis results

On 400 labeled incidents, the random forest predicted the injected fault
type correctly **292 times** and the affected scope correctly **336 times**.
These are separate tasks. A scope prediction says whether the injection
affected a service, pod or node. It cannot identify which specific one.

## Experiment

The [AIOps Challenge 2025 dataset from AgenticOpsEval](https://www.aiops.cn/gitlab/aiops-live-benchmark/agenticopseval/-/tree/main/AIOps2025)
is licensed [CC BY-NC 4.0](https://creativecommons.org/licenses/by-nc/4.0/).
All 18 archives matched the published MD5 values. Seventeen dates contained
labeled cases. The benchmark supplies the start of each fault, and the
classifier uses the following five minutes of telemetry.

Every case has metrics, 379 have logs and 357 have traces. All three signals
are available for 355 cases. The 844 numeric columns include 64 summaries
of cumulative counters that we excluded, leaving 780 inputs. The evaluator
fits preprocessing and models separately on 16 days, predicts the remaining
day and repeats until every day has been held out once.

## Pooled predictions on held-out days

| Target | Classifier | Accuracy | Balanced accuracy | Macro-F1 |
|---|---|---:|---:|---:|
| Fault type (18 classes) | Majority class | 11.25% | 5.56% | 0.0112 |
| Fault type | Shallow decision tree | 29.00% | 21.93% | 0.1859 |
| Fault type | Random forest | 73.00% | 69.75% | 0.6902 |
| Scope (3 classes) | Majority class | 48.75% | 33.33% | 0.2185 |
| Scope | Shallow decision tree | 79.25% | 79.04% | 0.7836 |
| Scope | Random forest | 84.00% | 83.32% | 0.8402 |

The shallow tree learns thresholds from the training days for these
classification tasks. The platform's existing availability, counter and
log rules perform incident detection, which requires separate evaluation.

## Where the model struggled

- The forest recognized **1 of 15 pod kills**. It predicted memory stress in
  seven cases. All 15 injections were shorter than the five-minute window,
  so some of the measurements may capture recovery.
- It recognized **2 of 21 network loss cases**. It classified 15 as network
  corruption. In the reverse direction, it classified 10 of the 27 network
  corruption cases as network loss.
- Fault-type accuracy varied from 11/24 on June 24 to 19/21 on June 28.
  These results describe the benchmark environment. Performance on a new
  application remains unknown.

The next experiment should examine short windows for pod restarts and
compare available network measurements across loss and corruption cases.
Use fresh evaluation data or nested validation for any tuning informed by
these results. Live detection and diagnosis on Sentinel remain separate.

## Reproduction

Follow the [benchmark workflow](README.md#external-benchmark-aiops-challenge-2025)
and [evaluation protocol](AIOPS2025_IMPORT_PLAN.md#evaluation-protocol).
This run used Python 3.13.9, NumPy 2.3.5, PyArrow 21.0.0, scikit-learn
1.7.2, feature schema `aiops2025_numeric_v2` and seed 42.
The ground-truth SHA-256 was
`e79a77f610b4a0d08f23c3a6d6aa96576035e4b7f5ec481abae90801d5e70eb0`.
The per-case predictions and confusion matrices are in the local output
folder. Scores come from cross-validation. The two saved forests were
then refitted on the full dataset for offline reuse.
