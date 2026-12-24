"""On-demand incident evidence and optional experimental fault-type ranking."""

import logging
import math
import os
from contextlib import closing
from datetime import timedelta
from functools import lru_cache
from pathlib import Path

import psycopg2
import yaml
from fastapi import APIRouter, HTTPException, Path as PathParam
from psycopg2.extras import RealDictCursor

if __package__:
    from . import request_features as features
    from .request_evidence import explain_requests
    from .operational_evidence import attach_operations
else:
    import request_features as features
    from request_evidence import explain_requests
    from operational_evidence import attach_operations

router = APIRouter()
logger = logging.getLogger(__name__)
HERE = Path(__file__).resolve().parent
CONFIG = HERE / "diagnosis.yaml" if not __package__ else HERE.parent / "registry" / "diagnosis.yaml"
MODEL_DIR = HERE / "request_model" if not __package__ else HERE.parent / "ml" / "outputs" / "request_model"
MODELS = {
    features.SCHEMA: MODEL_DIR / "forest.joblib",
    features.EXTENDED_SCHEMA: MODEL_DIR / "forest_v2.joblib",
}


def diagnosis_config(service):
    """Only a reviewed mapping can enable the model for an application."""
    if not CONFIG.exists():
        return None, None, ()
    config = yaml.safe_load(CONFIG.read_text(encoding="utf-8"))
    if not isinstance(config, dict) or not isinstance(config.get("services"), dict):
        raise ValueError("Invalid diagnosis configuration")
    mapping = config["services"].get(service)
    if mapping is None:
        return None, None, ()
    if (not isinstance(mapping, dict)
            or not all(isinstance(v, str) and v.strip() and v != "up" and not v.endswith("_total")
                       for v in mapping.values())
            or len(set(mapping.values())) != len(mapping)):
        raise ValueError("Expected distinct aggregate request gauges")
    features.schema_for(mapping)
    profiles = config.get("request_timings", {})
    extra = profiles.get(service) if isinstance(profiles, dict) else None
    if extra is not None and (
        not isinstance(extra, dict)
        or set(extra) != {"processing_duration_seconds", "dependency_duration_seconds"}
        or not all(isinstance(v, str) and v.strip() and v != "up" and not v.endswith("_total")
                   for v in extra.values())
        or len(set(extra.values()) | set(mapping.values())) != len(mapping) + 2
    ):
        logger.warning("Ignoring invalid optional request timings for %s", service)
        extra = None
    exclusions = config.get("unsupported_fault_types", {})
    if not isinstance(exclusions, dict):
        raise ValueError("Expected unsupported_fault_types keyed by service")
    blocked = exclusions.get(service, [])
    if not isinstance(blocked, list) or not all(isinstance(v, str) and v.strip() for v in blocked):
        raise ValueError("Expected a list of unsupported fault types")
    return mapping, extra, tuple(v.strip().casefold() for v in blocked)


def profile_for(service):
    return diagnosis_config(service)[:2]


def mapping_for(service):
    return profile_for(service)[0]


@lru_cache(maxsize=2)
def load_model(schema, modified_ns):
    # Fixed, read-only mount containing the locally trained model. Never accept
    # a path or a serialized object from the HTTP caller.
    import joblib
    import sklearn

    bundle = joblib.load(MODELS[schema])
    _, columns = features.PROFILES[schema]
    if (bundle["schema"] != schema or bundle["columns"] != columns
            or bundle["minutes"] != features.MINUTES or bundle["sklearn"] != sklearn.__version__
            or bundle["model"].n_features_in_ != len(columns)):
        raise ValueError("Incompatible classifier")
    return bundle


def rank(summaries):
    try:
        schema = features.schema_for(summaries)
        values = features.vector(summaries)
    except ValueError as exc:
        return {"status": "insufficient_evidence", "reason": str(exc)}
    try:
        bundle = load_model(schema, MODELS[schema].stat().st_mtime_ns)
        return rank_vector(bundle, values)
    except Exception:
        # Optional inference must never hide the detector's original evidence.
        logger.exception("Request classifier unavailable")
        return {"status": "model_unavailable", "reason": "Missing or incompatible request classifier."}


def rank_vector(bundle, values):
    """Apply identical range and score checks to API and research predictions."""
    if not all(math.isfinite(v) for v in values):
        return {"status": "insufficient_evidence", "reason": "Non-finite feature value."}
    unusual = features.outside_range(values, bundle["lower"], bundle["upper"], bundle["columns"])
    if unusual:
        return {"status": "outside_training_range", "features": unusual}
    model = bundle["model"]
    scores = model.predict_proba([values])[0]
    ranked = sorted(zip(model.classes_, scores), key=lambda pair: pair[1], reverse=True)
    if ranked[0][1] < features.MIN_SCORE:
        return {"status": "inconclusive", "reason": "No fault type reached the minimum model score."}
    return {
        "status": "experimental",
        "interpretation": "Similarity to benchmark faults. Scores are uncalibrated and do not prove a cause.",
        "candidates": [{"fault_type": str(label), "score": round(float(score), 4)}
                       for label, score in ranked[:3] if score > 0],
    }


def check_applicability(result, blocked):
    """Reject an impossible first choice without promoting a weaker alternative."""
    if not blocked or result.get("status") != "experimental" or not result.get("candidates"):
        return result
    candidates = result["candidates"]
    if candidates[0]["fault_type"].casefold() in blocked:
        return {"status": "inconclusive", "candidates": [],
                "reason": "The first choice is incompatible with the registered service environment."}
    return {**result, "candidates": [c for c in candidates if c["fault_type"].casefold() not in blocked]}


def check_timing_conflict(result, evidence):
    """Avoid elevating network diagnoses when measured local work explains the slowdown."""
    if result.get("status") != "experimental" or not result.get("candidates"):
        return result
    first = result["candidates"][0]["fault_type"]
    if first not in {"network delay", "network loss", "network corrupt"}:
        return result
    if any(f.get("timing_signal") == "processing_duration_seconds"
           for f in evidence.get("findings", [])):
        return {"status": "inconclusive", "candidates": [],
                "reason": "Network ranking withheld because measured service processing dominates the slowdown."}
    return result


def related_events(cursor, service_id, detected_at, evidence):
    """Correlate structured events with the breached series, independently of ML."""
    if not isinstance(evidence, dict) or evidence.get("detection") != "increase":
        return []
    seconds = evidence.get("lookback_seconds")
    if not isinstance(seconds, int) or seconds <= 0:
        return []
    start = detected_at - timedelta(seconds=min(seconds, 3600))
    keys = ("component", "event", "source", "dataset")
    matches = []
    for series in evidence.get("breached_series", []):
        labels = series.get("labels") or {}
        match = {key: labels[key] for key in keys if labels.get(key)}
        if "event" in match and len(match) > 1 and match not in matches:
            matches.append(match)
    if not matches:
        return []
    # Never expose raw log bodies, file paths or arbitrary attributes.
    cursor.execute(
        """SELECT id, occurred_at, level, metadata->'attributes' AS attrs
           FROM logs WHERE service_id = %s AND occurred_at >= %s AND occurred_at <= %s
             AND metadata->'attributes'->>'event' IS NOT NULL
           ORDER BY occurred_at DESC, id DESC LIMIT 500""",
        (service_id, start, detected_at),
    )
    rows = cursor.fetchall()
    matched = [row for row in rows if any(
        all(row["attrs"].get(k) == v for k, v in match.items()) for match in matches
    )][:10]
    if not matched:
        return []
    events = []
    for row in rows:
        attrs = row["attrs"]
        direct = row in matched
        if not direct and not any(
            attrs.get("source") and attrs["source"] == other["attrs"].get("source")
            and attrs.get("component") == other["attrs"].get("component")
            and row["occurred_at"] >= other["occurred_at"]
            for other in matched
        ):
            continue
        fields = {k: attrs[k] for k in (*keys, "status", "reason")
                  if isinstance(attrs.get(k), str) and len(attrs[k]) <= 100
                  and all(c.isalnum() or c in "._-" for c in attrs[k])}
        events.append({"log_id": row["id"], "occurred_at": row["occurred_at"],
                       "level": row["level"], "matches_metric_labels": direct, **fields})
    # Keep matches even if there are many follow-up events.
    selected = sorted(events, key=lambda event: not event["matches_metric_labels"])[:20]
    return sorted(selected, key=lambda event: (event["occurred_at"], event["log_id"]))


def reference_minutes(cursor, service_id, start, names, labels=None, timings=None):
    """Use three earlier minutes and skip the minute immediately before detection."""
    ref_end = start - timedelta(minutes=features.GUARD_MINUTES)
    ref_start = ref_end - timedelta(minutes=features.BASELINE_MINUTES)
    cursor.execute(
        """SELECT EXISTS (SELECT FROM incidents WHERE service_id=%s AND detected_at < %s
                            AND (resolved_at IS NULL OR resolved_at > %s)) AS other_incident,
                  EXISTS (SELECT FROM metrics WHERE service_id=%s AND name='up' AND value=0
                            AND collected_at >= %s AND collected_at < %s) AS failed_scrape""",
        (service_id, ref_end, ref_start, service_id, ref_start, ref_end))
    quality = cursor.fetchone()
    if any(quality.values()):
        return [], ["Reference period contains another incident or failed scrape."]
    rows, _, problems = request_minutes(cursor, service_id, ref_start, ref_end, names,
                                        features.BASELINE_MINUTES, labels=labels, timings=timings)
    return rows, problems


def read_window(cursor, service_id, start, end, names, *, compare_reference=False, timings=None):
    window = (service_id, start, end)
    cursor.execute(
        """SELECT name, COUNT(*) AS samples,
                  COUNT(*) FILTER (WHERE value = 0) AS zeros
           FROM metrics WHERE service_id = %s AND collected_at >= %s AND collected_at < %s
           GROUP BY name ORDER BY name""", window,
    )
    counts = {row["name"]: row for row in cursor.fetchall()}
    cursor.execute(
        """SELECT level, COUNT(*) AS records
           FROM logs WHERE service_id = %s AND occurred_at >= %s AND occurred_at < %s
             AND collected_at < %s GROUP BY level""", (*window, end),
    )
    telemetry = {
        "metric_samples": {name: item["samples"] for name, item in counts.items()},
        "failed_scrapes": counts.get("up", {}).get("zeros"),
        "log_records_by_level": {row["level"]: row["records"] for row in cursor.fetchall()},
    }
    labels = {}
    selected, quality, problems = request_minutes(cursor, service_id, start, end, names, features.MINUTES,
                                                   labels=labels, timings=timings)
    telemetry.update(quality)
    summaries = {}
    if not problems:
        summaries = {key: features.summarize([row[key] for row in selected]) for key in names}
        telemetry["request_summaries"] = summaries
    if compare_reference:
        if problems:
            telemetry["request_evidence"] = {"status": "insufficient_evidence", "reasons": problems}
        else:
            before, issues = reference_minutes(cursor, service_id, start, names, labels=labels, timings=timings)
            telemetry["request_evidence"] = (
                {"status": "insufficient_evidence", "reasons": issues}
                if issues else explain_requests(before, selected)
            )
    return telemetry, summaries, problems


def request_minutes(cursor, service_id, start, end, names, count, *, labels=None, timings=None):
    """Select one complete poll per minute for a half-open interval."""
    window = (service_id, start, end)
    telemetry = {}
    cursor.execute(
        """SELECT name, value, labels, collected_at FROM metrics
           WHERE service_id = %s AND collected_at >= %s AND collected_at < %s
             AND name = ANY(%s) ORDER BY collected_at, id LIMIT 5001""", (*window, list(names.values())),
    )
    rows = cursor.fetchall()
    if len(rows) > 5000:
        return [], telemetry, ["Too many samples. Supply a single aggregate series per gauge."]
    reverse = {raw: key for key, raw in names.items()}
    if labels is None:
        labels = {}
    readings = {key: {} for key in names}
    problems = set()
    for row in rows:
        metric = reverse[row["name"]]
        when = row["collected_at"]
        value = row["value"]
        if (not math.isfinite(value) or value < 0 or (metric in features.FRACTIONS and value > 1)):
            problems.add(f"Invalid value for {metric}")
            continue
        if (labels.setdefault(metric, row["labels"]) != row["labels"]
                or when in readings[metric]):
            problems.add(f"Expected one stable aggregate series for {metric}")
            continue
        readings[metric][when] = value

    # Prometheus samples from one poll use the same PostgreSQL transaction time.
    # Pick the last complete scrape in each minute, never mix separate polls.
    shared = set.intersection(*(set(series) for series in readings.values()))
    minutes = {int((when - start).total_seconds() // 60): when for when in sorted(shared)}
    telemetry["complete_minutes"] = len(minutes)
    telemetry["missing_metrics"] = [key for key, series in readings.items() if not series]
    if set(minutes) != set(range(count)):
        problems.add("Each minute needs a scrape containing all mapped request gauges.")
    if "max_latency_seconds" in readings and any(
        readings["max_latency_seconds"][when] < readings["latency_seconds"][when] for when in shared
    ):
        problems.add("Maximum latency cannot be lower than mean latency.")
    if problems:
        return [], telemetry, sorted(problems)
    selected = [{key: series[minutes[i]] for key, series in readings.items()} for i in range(count)]
    if timings:
        attach_timings(cursor, service_id, timings, labels, [minutes[i] for i in range(count)], selected)
        attach_operations(cursor, service_id, labels, [minutes[i] for i in range(count)], selected)
    return selected, telemetry, []


def attach_timings(cursor, service_id, timings, labels, times, selected):
    """Optional timings must match each selected poll without changing ML sample selection."""
    cursor.execute("""SELECT name, value, labels, collected_at FROM metrics
                      WHERE service_id=%s AND name=ANY(%s) AND collected_at=ANY(%s)
                      LIMIT %s""", (service_id, list(timings.values()), times, 2*len(times)+1))
    reverse = {v: k for k, v in timings.items()}
    by_time = {t: {} for t in times}
    for row in cursor.fetchall():
        key, value = reverse[row["name"]], row["value"]
        slot = by_time[row["collected_at"]]
        if (key in slot or labels.setdefault(key, row["labels"]) != row["labels"]
                or not math.isfinite(value) or value < 0):
            return
        slot[key] = value
    if all(len(slot) == 2 for slot in by_time.values()):
        for sample, t in zip(selected, times, strict=True):
            sample.update(by_time[t])


@router.get("/incidents/{incident_id}/diagnosis")
def diagnosis(incident_id: int = PathParam(ge=1, le=2147483647)) -> dict:
    """Return the detector's evidence and optional five-minute ML suggestions."""
    database_url = os.getenv("DATABASE_URL")
    if not database_url:
        raise HTTPException(status_code=503, detail="Database is not configured")

    try:
        with closing(psycopg2.connect(database_url)) as connection:
            connection.set_session(readonly=True, isolation_level="REPEATABLE READ")
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute(
                    """SELECT i.id, i.service_id, s.name AS service, i.title, i.severity,
                              i.status, i.source, i.detected_at, i.resolved_at, i.evidence,
                              i.probable_root_cause, i.impact_assessment, i.recommended_action,
                              NOW() AS as_of
                       FROM incidents i JOIN services s ON s.id = i.service_id
                       WHERE i.id = %s""", (incident_id,),
                )
                incident = cursor.fetchone()
                if not incident:
                    raise HTTPException(status_code=404, detail="Incident not found")
                start = incident["detected_at"]
                end = start + timedelta(minutes=features.MINUTES)
                as_of = incident.pop("as_of")
                config_error = False
                try:
                    mapping, timings, blocked = diagnosis_config(incident["service"])
                except (OSError, ValueError, yaml.YAMLError):
                    config_error = True
                    mapping = timings = None
                    logger.exception("Could not read request metric mapping")
                names = mapping or {key: key for key in features.METRICS}
                service_id = incident.pop("service_id")
                events = related_events(cursor, service_id, start, incident["evidence"])
                telemetry, summaries, problems = read_window(
                    cursor, service_id, start, min(as_of, end), names,
                    compare_reference=bool(mapping) and as_of >= end,
                    timings=timings,
                )
    except psycopg2.Error as exc:
        logger.error("Incident telemetry query failed (%s, SQLSTATE %s)", type(exc).__name__, exc.pgcode)
        raise HTTPException(status_code=503, detail="Could not read incident telemetry") from exc

    if config_error:
        result = {"status": "configuration_error"}
    elif not mapping:
        result = {"status": "not_enabled", "reason": "No reviewed request metric mapping for this service."}
    elif as_of < end:
        result = {"status": "collecting", "ready_at": end}
    elif problems:
        result = {"status": "insufficient_evidence", "reasons": problems}
    else:
        applicable = check_applicability(rank(summaries), blocked)
        result = check_timing_conflict(applicable, telemetry.get("request_evidence", {}))
    return {
        "incident": dict(incident),
        "related_events_before_detection": events,
        "window": {"start": start, "end_exclusive": end, "as_of": as_of},
        "telemetry": telemetry,
        "ml": {"schema": features.schema_for(names), "metric_names": names, "candidates": [], **result},
    }
