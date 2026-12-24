# Choosing a classifier for probable fault type

The collector opens incidents using rules. This experiment compares how
four classifiers rank a fault type from 46 measurements after detection.
The benchmark starts its five-minute window at the known injection time.
The lab starts at detection. No model was deployed by this experiment.

## Results on 397 benchmark cases

Each fold holds out an entire archive day and trains on the other days
plus all eight lab cases. There are 17 folds. First-choice accuracy and
macro-F1 include withheld decisions. Macro-F1 weights each fault type equally.

| Classifier | First choice correct | Accuracy | Macro-F1 | Issued | Correct among issued |
|---|---:|---:|---:|---:|---:|
| Most frequent class | 45 | 11.34% | 0.0113 | 371 | 42/371 |
| Decision tree | 72 | 18.14% | 0.1741 | 68 | 36/68 |
| Logistic regression | 110 | 27.71% | 0.2729 | 88 | 46/88 |
| Random forest | 152 | 38.29% | 0.3377 | 75 | 65/75 |

The tree uses maximum depth four and at least eight observations per leaf.
Logistic regression fits a standard scaler inside each training fold.
The forest uses 200 trees. All three use balanced class weights. The
majority control always selects the most frequent training label.
Every method uses the same training range check and minimum score of 0.50.
These scores are uncalibrated and their meanings differ across methods.

The forest achieved the best first-choice accuracy and macro-F1 in this
comparison. It issued suggestions for just 18.89% of benchmark cases.
The mixed forest remains offline because its macro-F1 was below the
external-only forest's 0.3479 and the lab covers only two scenarios.

## Dataset and error analysis

The final two columns count benchmark cases by **true** class. The last
column counts suggestions issued for those cases, including wrong ones.

| Fault | Benchmark | Lab | Combined | Forest first choice correct | Forest issued |
|---|---:|---:|---:|---:|---:|
| Code error | 20 | 4 | 24 | 15 | 5 |
| CPU stress | 22 | 0 | 22 | 9 | 1 |
| DNS error | 21 | 0 | 21 | 13 | 12 |
| I/O fault | 28 | 0 | 28 | 10 | 0 |
| JVM CPU | 13 | 0 | 13 | 7 | 1 |
| JVM exception | 13 | 0 | 13 | 0 | 0 |
| JVM garbage collection | 14 | 0 | 14 | 1 | 0 |
| JVM latency | 15 | 0 | 15 | 5 | 0 |
| Memory stress | 20 | 0 | 20 | 2 | 0 |
| Network corruption | 27 | 0 | 27 | 15 | 7 |
| Network delay | 25 | 4 | 29 | 20 | 12 |
| Network loss | 21 | 0 | 21 | 1 | 5 |
| Node CPU stress | 21 | 0 | 21 | 2 | 0 |
| Node disk fill | 21 | 0 | 21 | 0 | 0 |
| Node memory stress | 38 | 0 | 38 | 15 | 0 |
| Pod failure | 45 | 0 | 45 | 29 | 26 |
| Pod kill | 15 | 0 | 15 | 0 | 1 |
| Target port misconfiguration | 18 | 0 | 18 | 8 | 5 |
| **Total** | **397** | **8** | **405** | **152** | **75** |

## Results on held-out lab runs

Each of four folds withheld both injections from one run. The training
set contained the remaining six lab examples and 397 benchmark cases.
The forest and logistic regression each issued four correct suggestions
and withheld four. The tree withheld all eight. The majority control
issued four incorrect suggestions. A single split on server errors alone
separated both lab scenarios in a separate two-class experiment.

All runs share one application implementation. A useful next test would
hold out a different application and include two causes of the same
symptom, such as local processing delay and downstream delay. This would
test whether the classifier can distinguish causes when both produce slow
responses with successful HTTP status codes.
