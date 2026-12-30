"""Read-only, opt-in comparison for request incidents. Never changes an incident."""

import hashlib
import io
import json
import logging
import os
import re
from contextlib import closing
from datetime import timedelta
from functools import lru_cache

import psycopg2
import yaml
from fastapi import APIRouter, BackgroundTasks, HTTPException, Path as PathParam
from psycopg2.extras import RealDictCursor

if __package__:
    from . import diagnosis
    from .operational_evidence import SIGNALS
    from .request_features import EXTENDED_METRICS, MINUTES
else:
    import diagnosis
    from operational_evidence import SIGNALS
    from request_features import EXTENDED_METRICS, MINUTES

router = APIRouter()
logger = logging.getLogger("uvicorn.error")
CONFIG = diagnosis.CONFIG.with_name("shadow.yaml")
MODEL = diagnosis.MODEL_DIR / "selective_request_v1_shadow.joblib"
SOURCE = "threshold_metric_request_violations"


def settings():
    config = yaml.safe_load(CONFIG.read_text(encoding="utf8"))
    if not isinstance(config, dict):
        raise ValueError("Invalid shadow configuration")
    services = config.get("services")
    digest = config.get("model_sha256")
    if (not isinstance(services, list) or not all(isinstance(s, str) and s for s in services)
            or not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest)):
        raise ValueError("Invalid shadow configuration")
    return services, digest


@lru_cache(maxsize=1)
def load_bundle(digest, modified_ns):
    return verified_bundle(MODEL, digest)


def verified_bundle(path, digest):
    """Only deserialize pinned bytes from the fixed, locally provisioned file."""
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != digest:
        raise ValueError("Shadow artifact digest mismatch")
    import joblib
    import numpy as np
    from ml.train_selective_diagnosis import COLUMNS, HEALTHY, SCHEMA, SUPPORTED, UNKNOWN

    bundle = joblib.load(io.BytesIO(data))
    lower, upper = np.asarray(bundle["lower"]), np.asarray(bundle["upper"])
    if (bundle["schema"] != SCHEMA or bundle["offline_only"] is not True
            or tuple(bundle["columns"]) != COLUMNS or bundle["model"].n_features_in_ != len(COLUMNS)
            or set(bundle["model"].classes_) != SUPPORTED | {HEALTHY, UNKNOWN}
            or lower.shape != (len(COLUMNS),) or lower.shape != upper.shape
            or not np.isfinite([lower, upper]).all() or (lower > upper).any()):
        raise ValueError("Incompatible selective forest")
    return bundle


def infer(cur, row, evidence, bundle, blocked):
    from ml.hybrid_diagnosis import SIGNAL_LABEL, combine
    from ml.train_selective_diagnosis import decide, extract

    # The offline experiment also uses the detection anchor for prospective
    # comparisons. Do not query injected labels or use a fault start timestamp.
    try:
        _, x = extract(cur, dict(row, start_time=row["detected_at"]))
    except ValueError:
        return {"status": "insufficient_evidence", "reason": "incomplete_or_unclean_history"}
    prediction = decide(bundle, x)
    signals = {v: k for k, v in SIGNAL_LABEL.items()}
    label = prediction["cause"]
    if label and label.casefold() in blocked:
        prediction = dict(prediction, cause=None, decision="excluded")
    result = combine(evidence, prediction)
    # Report portable evidence names, not fixture-specific training labels.
    comparison = {key: signals.get(result[key]) for key in ("rule", "expanded_rule", "ml", "hybrid")}
    return dict(status="suggestion" if result["hybrid"] else "insufficient_evidence",
                reason=result["reason"], comparison=comparison,
                model_status="outside_training_range" if prediction["outside_range"] else
                             "issued" if prediction["cause"] else prediction["decision"],
                outside_range=prediction["outside_range"],
                probable_root_cause=result["probable_root_cause"],
                impact_risk=result["impact_risk"], recommended_action=result["recommended_action"],
                evidence=result["evidence"])


def evaluate(cur, row, *, advisory_bundle=None):
    services, digest = settings()
    if row["service"] not in services or row["source"] != SOURCE:
        return {"status": "not_enabled"}
    mapping, timings, blocked = diagnosis.diagnosis_config(row["service"])
    if not timings or set(mapping or {}) != set(EXTENDED_METRICS):
        return {"status": "not_enabled", "reason": "unreviewed_profile"}
    start = row["detected_at"]
    end = start + timedelta(minutes=MINUTES)
    if row["as_of"] < end:
        return {"status": "collecting", "ready_at": end}
    telemetry, _, problems = diagnosis.read_window(
        cur, row["service_id"], start, end, mapping, compare_reference=True, timings=timings)
    evidence = telemetry.get("request_evidence", {})
    if (problems or telemetry.get("failed_scrapes") != 0
            or evidence.get("status") not in {"observed", "no_sustained_change"}
            or not set(SIGNALS) <= evidence.get("operational_metrics", {}).keys()
            or not timings.keys() <= evidence.get("metrics", {}).keys()):
        return {"status": "insufficient_evidence", "reason": "incomplete_telemetry"}
    try:
        if advisory_bundle is None:
            bundle = load_bundle(digest, MODEL.stat().st_mtime_ns)
        else:
            digest, bundle = advisory_bundle
        comparison = infer(cur, row, evidence, bundle, blocked)
    except psycopg2.Error:
        raise
    except Exception as exc:
        logger.warning("Shadow model unavailable (%s)", type(exc).__name__)
        return {"status": "model_unavailable"}
    return dict(model_schema=bundle["schema"], model_sha256=digest, **comparison)


@router.get("/incidents/{incident_id}/diagnosis/shadow")
def shadow(incident_id: int = PathParam(ge=1, le=2147483647)) -> dict:
    """Preview candidate evidence without overriding the operational diagnosis."""
    result = dict(incident_id=incident_id, mode="shadow", affects_incident=False)
    database_url = os.getenv("DATABASE_URL")
    if not database_url:
        raise HTTPException(status_code=503, detail="Database is not configured")
    try:
        with closing(psycopg2.connect(database_url, connect_timeout=5)) as db:
            db.set_session(readonly=True, isolation_level="REPEATABLE READ")
            with db.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute("SET LOCAL statement_timeout = '5s'")
                cur.execute("""SELECT i.service_id, s.name AS service, i.source, i.detected_at, NOW() AS as_of
                               FROM incidents i JOIN services s ON s.id=i.service_id WHERE i.id=%s""",
                            (incident_id,))
                row = cur.fetchone()
                if not row:
                    raise HTTPException(status_code=404, detail="Incident not found")
                result.update(service=row["service"], **evaluate(cur, row))
    except (OSError, yaml.YAMLError, ValueError):
        result.update(status="configuration_error")
    except psycopg2.Error as exc:
        logger.warning("Shadow telemetry unavailable (%s)", type(exc).__name__)
        raise HTTPException(status_code=503, detail="Could not read shadow telemetry") from exc
    return result


def log_comparison(incident_id):
    try:
        report = shadow(incident_id)
        fields = ("incident_id", "model_sha256", "status", "reason", "model_status", "comparison")
        logger.info("hybrid_shadow %s", json.dumps({k: report[k] for k in fields if k in report}))
    except Exception as exc:
        logger.warning("Shadow comparison failed for incident %d (%s)", incident_id, type(exc).__name__)


def schedule_shadow(incident_id: int, background_tasks: BackgroundTasks):
    if os.getenv("AIOPS_HYBRID_SHADOW", "").lower() == "true":
        background_tasks.add_task(log_comparison, incident_id)
