"""Directional deviations and a held-out score cutoff for pipeline telemetry."""

import math
from statistics import median

FIT_SIZE = 32
CALIBRATION_SIZE = 32
REQUIRED = FIT_SIZE + CALIBRATION_SIZE
MAD_LIMIT = 3.5
SUPPORT_LIMIT = 2.5
DIRECTION = {"duration_seconds": 1, "records": -1}
MIN_CHANGE = {"duration_seconds": .50, "records": .25}


def reference(history):
    """Robust scale with a 5% relative floor for near-constant measurements."""
    stats = {}
    for key in DIRECTION:
        values = [r.get(key) for r in history]
        if not values or any(x is None or not math.isfinite(x) or x < 0 for x in values):
            continue
        center = median(values)
        if center <= 0:
            continue
        mad = median(abs(x-center) for x in values)
        stats[key] = dict(median=center, mad=mad, scale=max(1.4826*mad, .05*center))
    return stats


def deviations(row, stats):
    # Longer duration and fewer output records are the two risks being tested.
    return {k: max(0., DIRECTION[k]*(row[k]-s["median"])/s["scale"])
            for k, s in stats.items() if row.get(k) is not None and math.isfinite(row[k]) and row[k] >= 0}


def calibrated_forest(fit, calibration, sample, minimum_score):
    from sklearn.ensemble import IsolationForest

    if len(fit) != FIT_SIZE or len(calibration) != CALIBRATION_SIZE:
        raise ValueError("Expected separate complete fitting and calibration windows")
    forest = IsolationForest(n_estimators=100, random_state=42, n_jobs=1).fit(fit)
    scores = sorted(-forest.score_samples(calibration))
    cutoff = max(minimum_score, float(scores[math.ceil(.95*len(scores))-1]))
    score = float(-forest.score_samples([sample])[0])
    return dict(status="unusual" if score > cutoff else "within_baseline",
                threshold=cutoff, score=score)


def calibrated_mad(stats, calibration, sample):
    """Separate one-sided cutoffs. Never use the query to set its own reference."""
    if len(calibration) != CALIBRATION_SIZE:
        raise ValueError("Incomplete calibration history")
    thresholds = {}
    observed = deviations(sample, stats)
    validation = [deviations(r, stats) for r in calibration]
    for key in observed:
        if not all(key in v for v in validation):
            continue
        ordered = sorted(v[key] for v in validation)
        tail = ordered[math.ceil(.95*len(ordered))-1]
        minimum = MIN_CHANGE[key]*stats[key]["median"]/stats[key]["scale"]
        thresholds[key] = max(MAD_LIMIT, tail, minimum)
    hits = [key for key, cutoff in thresholds.items() if observed[key] > cutoff]
    status = "unusual" if hits else "within_baseline" if thresholds else "no_comparable_measurements"
    return dict(status=status, thresholds=thresholds, deviations=observed, signals=hits,
                reference=stats, fit_size=FIT_SIZE, calibration_size=CALIBRATION_SIZE)


def compare(row, prior, minimum_history, minimum_score, *, experiment=False):
    """Only earlier successful stage executions may be used. No fault labels."""
    prior = prior[-REQUIRED:]
    calibrated = dict(status="insufficient_history", minimum_history=REQUIRED)
    result = dict(mad=dict(status="insufficient_history", minimum_history=minimum_history,
                           threshold=MAD_LIMIT), calibrated_mad=calibrated)
    if experiment:
        forest = dict(status="insufficient_history", minimum_history=REQUIRED)
        result.update(directional_forest=forest, combined="insufficient_history",
                      support_threshold=SUPPORT_LIMIT)
    if len(prior) < minimum_history:
        return result

    train, calibration = prior[:FIT_SIZE], prior[FIT_SIZE:]
    # A rolling MAD estimate can use the most recent 32 examples. The forest's
    # preprocessing has to be fitted before the independent calibration block.
    stats = reference(prior[-FIT_SIZE:])
    changes = deviations(row, stats)
    if not changes:
        result["mad"]["status"] = "no_comparable_measurements"
        if experiment:
            result["combined"] = "no_comparable_measurements"
        if len(calibration) == CALIBRATION_SIZE:
            calibrated["status"] = "no_comparable_measurements"
        return result
    magnitude = max(changes.values())
    large = magnitude >= MAD_LIMIT
    result["mad"].update(status="unusual" if large else "within_baseline",
                         reference=stats, deviations=changes, score=magnitude)
    if len(calibration) != CALIBRATION_SIZE:
        return result

    fit_stats = reference(train)
    calibrated.update(calibrated_mad(fit_stats, calibration, row))
    if not experiment:
        return result
    vectors = [deviations(r, fit_stats) for r in prior + [row]]
    fields = [k for k in fit_stats if all(k in v for v in vectors)
              and len({v[k] for v in vectors[:FIT_SIZE]}) > 1]
    if not fields:
        forest["status"] = result["combined"] = "no_variation"
        return result
    data = [[v[k] for k in fields] for v in vectors]
    forest.update(calibrated_forest(data[:FIT_SIZE], data[FIT_SIZE:-1], data[-1], minimum_score),
                  features=fields, fit_size=FIT_SIZE, calibration_size=CALIBRATION_SIZE)
    support = any(changes.get(k, 0) >= SUPPORT_LIMIT for k in fields)
    unusual = large or (forest["status"] == "unusual" and support)
    result["combined"] = "unusual" if unusual else "within_baseline"
    return result
