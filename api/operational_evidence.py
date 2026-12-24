"""Additional measured signals for services with serial timing profiles."""

import math
from statistics import median


GAUGES = ("database_duration_seconds", "handler_cpu_seconds", "dependency_error_rate",
          "buffer_usage_ratio", "storage_usage_ratio")
COUNTERS = ("worker_restarts_total", "storage_write_failures_total", "handler_exceptions_total")
SIGNALS = GAUGES + COUNTERS


def attach_operations(cursor, service_id, labels, times, samples):
    """Match optional canonical series to the existing polls. Reject ambiguous series."""
    cursor.execute("""SELECT name, value, labels, collected_at FROM metrics
                      WHERE service_id=%s AND name=ANY(%s) AND collected_at=ANY(%s)
                      LIMIT %s""", (service_id, list(SIGNALS), times, len(SIGNALS)*len(times)+1))
    values = {name: {} for name in SIGNALS}
    invalid = set()
    rows = cursor.fetchall()
    if len(rows) > len(SIGNALS)*len(times):
        return
    for row in rows:
        name, value, when = row["name"], row["value"], row["collected_at"]
        if (not math.isfinite(value) or value < 0 or when in values[name]
                or labels.setdefault(name, row["labels"]) != row["labels"]
                or (name in GAUGES[2:] and value > 1)):
            invalid.add(name)
        values[name][when] = value
    for name, series in values.items():
        if name not in invalid and len(series) == len(times):
            for row, when in zip(samples, times, strict=True):
                row[name] = series[when]


def summarize_operations(before, during):
    """Produce numeric changes without using service IDs, labels or incident text."""
    result = {}
    for name in SIGNALS:
        if not all(name in row for row in before + during):
            continue
        incident = [row[name] for row in during]
        reference = [row[name] for row in before]
        if name in COUNTERS:
            sequence = reference + incident
            if any(b < a for a, b in zip(sequence, sequence[1:])):
                continue
            # Count only observed increases inside the incident window.
            result[name] = {"increases": [b-a for a, b in zip(incident, incident[1:])]}
        else:
            result[name] = {"reference_median": median(reference), "minute_values": incident}
    return result


GUIDANCE = {
    "database_duration_seconds": ("Database calls account for most of the added latency.",
                                  "Inspect slow queries, lock waits and connection pool usage."),
    "handler_cpu_seconds": ("More CPU time per request may be slowing the handler.",
                            "Profile the affected route and compare recent code changes."),
    "dependency_error_rate": ("A downstream service is returning more errors.",
                              "Check downstream status codes and dependency health."),
    "buffer_usage_ratio": ("The application buffer is near its configured limit.",
                           "Inspect queue depth, payload sizes and buffer release rates."),
    "storage_write_failures_total": ("Storage writes are failing.",
                                     "Check storage quotas, free space, permissions and write errors."),
    "handler_exceptions_total": ("The service is raising exceptions while processing requests.",
                                 "Group exception logs by route and stack trace."),
    "worker_restarts_total": ("Worker restarts coincide with failed requests.",
                              "Inspect worker exit reasons and recent deployment events."),
}


def corroborate(finding, operations, latency, consecutive):
    """Report alternatives when more than one signal matches a symptom."""
    matches = {}
    for name, data in operations.items():
        if name not in GUIDANCE:
            continue
        if name in COUNTERS:
            if finding["signal"] != "error_rate":
                continue
            hits = [False] + [v >= 1 for v in data["increases"]]
        else:
            hits = []
            for i, v in enumerate(data["minute_values"]):
                delta = v - data["reference_median"]
                if name in GAUGES[:2]:
                    extra = latency["minute_values"][i] - latency["reference_median"]
                    hit = (finding["signal"] == "latency_seconds" and
                           finding.get("timing_signal") == "processing_duration_seconds"
                           and delta >= .6 * extra and v <= latency["minute_values"][i] * 1.05)
                elif name == "buffer_usage_ratio":
                    hit = finding["signal"] == "error_rate" and v >= .95 and delta >= .1
                else:
                    hit = finding["signal"] == "error_rate" and delta >= .01
                hits.append(hit)
        supported = consecutive([hit and i in finding["minutes"] for i, hit in enumerate(hits, 1)])
        if supported:
            matches[name] = supported
    if matches:
        finding["operational_signals"] = matches
    if len(matches) == 1:
        key = next(iter(matches))
        finding["possible_cause"], finding["recommended_action"] = GUIDANCE[key]
