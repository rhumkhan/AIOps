"""Record and retrieve advisory decisions. No incident updates or remediation."""

import argparse
import hashlib
import json
import logging
import os
import re
import time
from contextlib import closing

import psycopg2
import yaml
from psycopg2.extras import Json, RealDictCursor

if __package__:
    from . import pipeline, shadow
else:
    import pipeline
    import shadow

MODEL = shadow.diagnosis.MODEL_DIR / "selective_request_v1_advisory.joblib"
POLICY = "detection_time_v1"
logger = logging.getLogger(__name__)


def configuration():
    services, _ = shadow.settings()
    config = yaml.safe_load(shadow.CONFIG.read_text(encoding="utf8"))
    digest = config.get("advisory_sha256") if isinstance(config, dict) else None
    if not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest):
        raise ValueError("Missing reviewed advisory digest")
    # A mapping or exclusion change must invalidate earlier recommendations.
    policy = hashlib.sha256(POLICY.encode() + shadow.diagnosis.CONFIG.read_bytes()).hexdigest()
    return services, digest, policy


def eligible(service, source, services):
    if service not in services or source != shadow.SOURCE:
        return False
    mapping, timing, _ = shadow.diagnosis.diagnosis_config(service)
    return bool(timing) and set(mapping or {}) == set(shadow.EXTENDED_METRICS)


def record(cur, row, digest, policy, bundle):
    result = shadow.evaluate(cur, row, advisory_bundle=(digest, bundle))
    if result["status"] not in {"suggestion", "insufficient_evidence"}:
        # A missing model or incomplete wait period is not a model decision.
        raise ValueError(f"Assessment deferred ({result['status']})")
    result.update(model_sha256=digest, model_schema=bundle["schema"])
    cur.execute("""INSERT INTO ml_predictions (incident_id, model_sha256, policy_sha256, assessment)
                   VALUES (%s, %s, %s, %s) ON CONFLICT DO NOTHING""",
                (row["id"], digest, policy, Json(result, dumps=lambda r: json.dumps(r, allow_nan=False))))
    return cur.rowcount


def run_batch(url):
    services, digest, policy = configuration()
    enabled = [s for s in services if eligible(s, shadow.SOURCE, services)]
    if not enabled:
        return 0
    with closing(psycopg2.connect(url, connect_timeout=5)) as db:
        with db, db.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SET LOCAL statement_timeout = '10s'")
            cur.execute("""SELECT i.id, i.service_id, i.source, i.detected_at, s.name AS service,
                                  NOW() AS as_of
                           FROM incidents i JOIN services s ON s.id=i.service_id
                           WHERE s.name=ANY(%s) AND i.source=%s
                             AND i.detected_at <= NOW() - %s * interval '1 minute'
                             AND NOT EXISTS (SELECT FROM ml_predictions p WHERE p.incident_id=i.id
                                             AND p.model_sha256=%s AND p.policy_sha256=%s)
                           ORDER BY i.detected_at, i.id LIMIT 50""",
                        (enabled, shadow.SOURCE, shadow.MINUTES, digest, policy))
            rows = cur.fetchall()
        if not rows:
            return 0
        bundle = shadow.verified_bundle(MODEL, digest)
        count = 0
        db.set_session(isolation_level="REPEATABLE READ")
        failed = 0
        for row in rows:
            if configuration() != (services, digest, policy):
                raise ValueError("Configuration changed during batch")
            try:
                with db, db.cursor(cursor_factory=RealDictCursor) as cur:
                    cur.execute("SET LOCAL statement_timeout = '10s'")
                    count += record(cur, row, digest, policy, bundle)
            except (psycopg2.Error, ValueError) as exc:
                logger.warning("Deferred incident %d (%s)", row["id"], type(exc).__name__)
                failed += 1
        if failed:
            raise ValueError(f"{failed} assessments deferred")
        return count


def lookup(incident):
    """Return only a matching recorded decision. No inference or writes on GET."""
    base = dict(mode="advisory", affects_incident=False)
    try:
        if incident.get("source") != shadow.SOURCE and incident.get("service") in pipeline.profiles():
            context = pipeline.lookup(incident["service"], 20, incident["detected_at"])
            if context:
                return context
        services, digest, policy = configuration()
        if not eligible(incident["service"], incident["source"], services):
            return dict(base, status="not_enabled")
        with closing(psycopg2.connect(os.environ["DATABASE_URL"], connect_timeout=3)) as db:
            db.set_session(readonly=True)
            with db.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute("SET LOCAL statement_timeout = '3s'")
                cur.execute("""SELECT evaluated_at, assessment FROM ml_predictions
                               WHERE incident_id=%s AND model_sha256=%s AND policy_sha256=%s""",
                            (incident["id"], digest, policy))
                row = cur.fetchone()
        if not row:
            return dict(base, status="pending")
        return dict(row["assessment"], **base, evaluated_at=row["evaluated_at"], policy_sha256=policy)
    except (psycopg2.Error, KeyError, ValueError, OSError, yaml.YAMLError) as exc:
        logger.warning("ML advisory unavailable (%s)", type(exc).__name__)
        return dict(base, status="unavailable")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--watch", action="store_true", help="Poll for mature request incidents every 30s")
    args = parser.parse_args()
    url = os.getenv("DATABASE_URL")
    if not url:
        from api.run_local import local_database_url
        url = local_database_url()
    while True:
        for kind, batch in (("pipeline", pipeline.run_batch), ("request", run_batch)):
            try:
                count = batch(url)
                if count or not args.watch:
                    print(f"Recorded {count} new {kind} advisory decisions.")
            except (ValueError, OSError, psycopg2.Error, yaml.YAMLError) as exc:
                if not args.watch:
                    raise
                logger.error("%s advisory batch failed (%s). Retrying in 30s.", kind, type(exc).__name__)
        if not args.watch:
            return
        time.sleep(30)


if __name__ == "__main__":
    main()
