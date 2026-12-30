"""Pipeline stage telemetry and chronological, per-stage anomaly comparisons."""

from collections import defaultdict
import math
from statistics import median

if __package__:
    from . import pipeline_robust
else:
    import pipeline_robust

MIN_HISTORY = 16
MAX_HISTORY = 64
MIN_PREVIEW = 4
SCORE_LIMIT = 0.60


def observations(samples, cfg, previous):
    """Decode one complete poll. Counter changes identify new completions."""
    by_name = defaultdict(list)
    for name, value, labels in samples:
        by_name[name].append((value, labels))
    info = by_name[cfg["instance_metric"]]
    if len(info) != 1 or info[0][0] != 1 or [v for v, _ in by_name["up"]] != [1]:
        return []
    instance = info[0][1].get(cfg["instance_label"])
    if not instance or not isinstance(instance, str):
        return []
    if previous.get("instance") != instance:
        previous.clear()
        previous.update(instance=instance, stages={})

    def values(field, label, key):
        return [(v, tags) for v, tags in by_name[cfg[field]] if tags.get(label) == key]

    def single(field, label, key):
        data = values(field, label, key)
        if len(data) == 1 and math.isfinite(data[0][0]) and data[0][0] >= 0:
            return data[0][0]
        return None

    def totals(field, label, key):
        counts = {cfg["success"]: 0, cfg["failure"]: 0}
        for value, tags in values(field, label, key):
            status = tags.get(cfg["outcome_label"])
            if status not in counts or not math.isfinite(value) or value < 0 or value != int(value):
                return None
            counts[status] += int(value)
        return [counts[cfg["success"]], counts[cfg["failure"]]]

    result = []
    label = cfg["stage_label"]
    stages = {tags.get(label) for _, tags in by_name[cfg["count"]]}
    for stage in sorted(s for s in stages if isinstance(s, str) and s):
        count = single("count", label, stage)
        duration = single("sum", label, stage)
        outcome = totals("outcomes", label, stage)
        if (not count or count != int(count) or duration is None or not outcome
                or sum(outcome) != count):
            continue
        old = previous["stages"].get(stage, dict(count=0, duration=0, outcome=[0, 0], fetch=[0, 0]))
        if count <= old["count"]:
            continue
        source = cfg.get("sources", {}).get(stage)
        fetch = totals("fetches", cfg["source_label"], source) if source else [0, 0]
        previous["stages"][stage] = dict(count=int(count), duration=duration, outcome=outcome, fetch=fetch)
        if (count != old["count"] + 1 or duration <= old["duration"]
                or any(a < b for a, b in zip(outcome, old["outcome"]))):
            continue  # A missed batch cannot be split into individual durations.
        row = dict(instance=instance, stage=stage, ordinal=int(count),
                   duration_seconds=duration-old["duration"], failed=outcome[1] > old["outcome"][1])
        if source:
            fallback = single("fallback", cfg["source_label"], source)
            row.update(source=source, records=single("records", cfg["source_label"], source),
                       fallback=fallback if fallback in (0, 1) else None)
            if fetch and old["fetch"]:
                delta = [a-b for a, b in zip(fetch, old["fetch"])]
                if min(delta) >= 0 and sum(delta):
                    row["fetch_error_fraction"] = delta[1]/sum(delta)
        result.append(row)
    return result


def anomaly_score(training, sample):
    from sklearn.ensemble import IsolationForest

    model = IsolationForest(n_estimators=100, random_state=42, n_jobs=1)
    model.fit(training)
    return float(-model.score_samples([sample])[0])


def assess(row, history, *, experiment=False):
    """History is chronological, from previous completions of this service and stage."""
    prior = [x for x in history if not x["failed"]][-MAX_HISTORY:]
    fields = ["duration_seconds", "records", "fallback", "fetch_error_fraction"]
    # Never impute unavailable readings. Use only fields comparable across this baseline.
    comparable = [k for k in fields if row.get(k) is not None and all(x.get(k) is not None for x in prior)]
    baseline = {k: median(x[k] for x in prior) for k in comparable} if prior else {}
    indicators = []
    if row["failed"]:
        indicators.append("stage_failed")
    if row.get("fallback"):
        indicators.append("fallback_served")
    if row.get("fetch_error_fraction", 0) > 0:
        indicators.append("fetch_error")
    if len(prior) >= MIN_PREVIEW:
        if row["duration_seconds"] >= 2 * baseline["duration_seconds"]:
            indicators.append("slow_stage")
        if "records" in baseline and row["records"] < .5 * baseline["records"]:
            indicators.append("low_record_count")

    features = [k for k in comparable if len({x[k] for x in prior}) > 1]
    ml = dict(method="isolation_forest", history=len(prior), minimum_history=MIN_HISTORY,
              features=features, status="insufficient_history", score=None, threshold=SCORE_LIMIT)
    if len(prior) >= MIN_PREVIEW:
        if not features:
            ml["status"] = "no_variation"
        else:
            def vector(data):
                return [data[k] for k in features]

            score = anomaly_score([vector(x) for x in prior], vector(row))
            ml["score"] = score
            if len(prior) >= MIN_HISTORY:
                ml["status"] = "unusual" if score >= SCORE_LIMIT else "within_baseline"
            else:
                ml["preview_only"] = True

    cause = impact = action = None
    if "fetch_error" in indicators or "fallback_served" in indicators:
        cause = "Source retrieval may be degraded. A fetch error or fallback was observed."
        impact = "Downstream results could be stale or incomplete if the issue persists."
        action = "Check source availability, fetch errors, retries and the freshness of the output."
    elif row["failed"]:
        cause = "The stage reported an execution failure. The underlying cause is unconfirmed."
        impact = "Later stages may have missing or delayed inputs."
        action = "Inspect this stage's logs and verify its inputs and dependencies."
    elif indicators or ml["status"] == "unusual":
        impact = "Check output completeness and delivery time before estimating user impact."
        action = "Compare stage duration, input size and output records with earlier runs."
    comparison = pipeline_robust.compare(row, prior, MIN_HISTORY, SCORE_LIMIT, experiment=experiment)
    return dict(model=ml, comparison=comparison, baseline=baseline,
                rule_signals=indicators, probable_root_cause=cause,
                impact_risk=impact, recommended_action=action, affects_incident=False)
