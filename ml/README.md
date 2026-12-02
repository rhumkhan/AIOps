# ML feature dataset pilot

This first dataset supports a narrow task: **classify the fault type for a
fault-lab incident that the threshold detector already opened**. It does not
train an outage detector or predict user impact.

## Feature window

For each detected `fault_labels` row, the builder reads the 30 seconds ending
at that incident's `detected_at` timestamp. It derives numeric metric summaries
(count, mean, min, max, first, last, delta, and standard deviation per metric)
and log counts by severity. It does not use incident evidence, message text,
fault names, run IDs, or the synthetic log marker as model inputs.

Each row is stored in `ml_feature_windows`; the original rows in `metrics`,
`logs`, and `otel_payloads` remain untouched. `run_id`, label, timestamps, and
`split_group_id` are metadata outside the feature JSON. Overlapping windows
share a split group so they cannot land on opposite sides of a train/test split.

The current five-per-type set is a small pipeline and rule-consistency pilot.
Collect more independent runs with varied fault duration and signal strength
before reporting model quality. At least dozens of independent runs per type
are preferable for a meaningful test set; this is a practical target, not a
universal minimum. Never split windows from one run or overlapping run group
across training and test data.

## Prepare the feature rows

Apply the migration once to an existing database:

```powershell
docker compose exec db psql -U aiops -d aiops -f /migrations/0004_ml_feature_windows.sql
```

Then build or refresh the derived feature rows:

```powershell
docker compose --profile ml run --rm --build feature-builder
```

The operation is repeatable: rebuilding updates each label's `v1` row rather
than duplicating it. New fault scenarios should be recorded after applying the
migration so their `incident_id` is linked explicitly.

Inspect the pilot rows:

```powershell
docker compose exec db psql -P pager=off -U aiops -d aiops -c "SELECT label, COUNT(*) AS examples, COUNT(DISTINCT split_group_id) AS split_groups FROM ml_feature_windows GROUP BY label ORDER BY label;"
```

No model is trained by this step. The next stage is a run-grouped train/test
comparison against the existing threshold rules, once there are enough varied
and independent runs.
