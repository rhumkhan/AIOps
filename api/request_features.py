"""Shared contract for the experimental five-minute request classifier."""

import math
from statistics import fmean, median, pstdev

SCHEMA = "request_shape_v1"
METRICS = ("request_rate", "latency_seconds", "error_rate")
EXTENDED_SCHEMA = "request_shape_v2"
EXTENDED_METRICS = METRICS + (
    "response_rate", "timeout_rate", "max_latency_seconds", "client_error_rate", "server_error_rate",
)
FRACTIONS = {"error_rate", "client_error_rate", "server_error_rate"}
MINUTES = 5
STATS = ("min", "max", "first", "last", "stddev")
MIN_SCORE = 0.5
COLUMNS = tuple(f"{metric}.{stat}" for metric in METRICS for stat in STATS) + ("error_rate.mean",)
EXTENDED_COLUMNS = COLUMNS + tuple(
    f"{metric}.{stat}" for metric in EXTENDED_METRICS[len(METRICS):] for stat in (*STATS, "mean")
)
PROFILES = {SCHEMA: (METRICS, COLUMNS), EXTENDED_SCHEMA: (EXTENDED_METRICS, EXTENDED_COLUMNS)}


def schema_for(names):
    for schema, (metrics, _) in PROFILES.items():
        if set(names) == set(metrics):
            return schema
    raise ValueError("Expected a complete request metric profile")


def summarize(values):
    return dict(min=min(values), max=max(values), first=values[0], last=values[-1],
                stddev=pstdev(values), mean=fmean(values))


def vector(summaries):
    """Compare traffic and latency shapes independently of their absolute scale."""
    result = []
    metrics, _ = PROFILES[schema_for(summaries)]
    for metric in metrics:
        row = summaries[metric]
        if not all(math.isfinite(value) and value >= 0 for value in row.values()):
            raise ValueError(f"Invalid values for {metric}")
        if metric in FRACTIONS:
            if row["max"] > 1:
                raise ValueError(f"{metric} must be a fraction from 0 to 1")
            scale = 1
        elif metric in ("latency_seconds", "max_latency_seconds"):
            scale = summaries["latency_seconds"]["mean"]
        else:
            # Responses and timeouts share the request denominator, even if zero.
            scale = summaries["request_rate"]["mean"]
        if scale <= 0:
            raise ValueError(f"Missing positive mean for {metric}")
        result.extend(row[stat] / scale for stat in STATS)
        if metric == "error_rate" or metric not in METRICS:
            result.append(row["mean"] / scale)
    return result


def outside_range(values, lower, upper, columns=COLUMNS):
    return [name for name, x, lo, hi in zip(columns, values, lower, upper, strict=True)
            if x < lo - 1e-9 or x > hi + 1e-9]


# Offline experiment. The API schemas above continue to use their
# original feature definitions and artifacts.
BASELINE_SCHEMA = "request_baseline_v1"
BASELINE_MINUTES = 3
GUARD_MINUTES = 1
BASELINE_COLUMNS = tuple(
    f"{metric}.{stat}" for metric in EXTENDED_METRICS for stat in (*STATS, "mean")
)
NO_RESPONSE_SCHEMA = "request_baseline_no_response_v1"
NO_RESPONSE_COLUMNS = tuple(name for name in BASELINE_COLUMNS if not name.startswith("response_rate."))


def baseline_vector(before, during):
    """Compare each minute with the service's own pre-incident median."""
    if len(before) != BASELINE_MINUTES or len(during) != MINUTES:
        raise ValueError("Incomplete reference or incident window")
    for row in [*before, *during]:
        for key in EXTENDED_METRICS:
            value = row[key]
            if not math.isfinite(value) or value < 0 or (key in FRACTIONS and value > 1):
                raise ValueError(f"Invalid {key}")
        if row["max_latency_seconds"] < row["latency_seconds"] or row["request_rate"] <= 0:
            raise ValueError("Inconsistent request measurements")

    def reading(row, key):
        # The two rates are measured over the same interval as request_rate.
        if key in ("response_rate", "timeout_rate"):
            return row[key] / row["request_rate"]
        return row[key]

    result = []
    for key in EXTENDED_METRICS:
        normal = median(reading(row, key) for row in before)
        values = [reading(row, key) for row in during]
        if key in ("request_rate", "latency_seconds", "max_latency_seconds"):
            if normal <= 0:
                raise ValueError(f"No positive baseline for {key}")
            changes = [x / normal for x in values]
        else:
            # Differences remain defined for a zero baseline error rate.
            changes = [x - normal for x in values]
        stats = summarize(changes)
        result.extend(stats[s] for s in (*STATS, "mean"))
    return result
