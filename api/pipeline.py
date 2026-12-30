"""Persist pipeline features and decisions separately. API calls only read them."""

import hashlib
import json
import os
from contextlib import closing
from pathlib import Path

import psycopg2
import yaml
from fastapi import APIRouter, HTTPException, Query
from psycopg2.extras import Json, RealDictCursor

if __package__:
    from . import pipeline_model as model
else:
    import pipeline_model as model

CONFIG = Path(__file__).resolve().parents[1] / "registry" / "pipelines.yaml"
VERSION = "pipeline_robust_v3"
router = APIRouter()
CORE = ("instance_metric", "instance_label", "stage_label", "count", "sum", "outcomes",
        "outcome_label", "success", "failure")
EXTRA = ("source_label", "records", "fallback", "fetches")


def profiles():
    if not CONFIG.exists():
        return {}
    data = yaml.safe_load(CONFIG.read_text(encoding="utf8"))
    if not isinstance(data, dict) or not isinstance(data.get("services"), dict):
        raise ValueError("Invalid pipeline registry")
    for name, cfg in data["services"].items():
        if not isinstance(name, str) or not isinstance(cfg, dict):
            raise ValueError("Expected named pipeline profiles")
        sources = cfg.get("sources", {})
        if not isinstance(sources, dict) or not all(
                isinstance(k, str) and isinstance(v, str) and k and v for k, v in sources.items()):
            raise ValueError("Invalid stage to source mapping")
        keys = CORE + EXTRA if sources else CORE
        if (not all(isinstance(cfg.get(k), str) and cfg[k] for k in keys)
                or cfg["success"] == cfg["failure"]):
            raise ValueError("Incomplete pipeline mapping")
    return data["services"]


def policy(cfg):
    return hashlib.sha256((VERSION + json.dumps(cfg, sort_keys=True)).encode()).hexdigest()


def save(cur, sid, version, when, row):
    cur.execute("""INSERT INTO ml_pipeline_windows
                   (service_id,policy,observed_at,instance,stage,ordinal,measurements)
                   VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING RETURNING id""",
                (sid, version, when, row["instance"], row["stage"], row["ordinal"], Json(row)))
    saved = cur.fetchone()
    if not saved:
        return 0
    cur.execute("""SELECT measurements FROM ml_pipeline_windows
                   WHERE service_id=%s AND policy=%s AND stage=%s AND observed_at<%s
                   AND measurements->>'failed'='false'
                   ORDER BY observed_at DESC LIMIT %s""",
                (sid, version, row["stage"], when, model.MAX_HISTORY))
    result = model.assess(row, [r["measurements"] for r in reversed(cur.fetchall())])
    cur.execute("INSERT INTO ml_pipeline_predictions (window_id,assessment) VALUES (%s,%s)",
                (saved["id"], Json(result)))
    return 1


def process(cur, name, cfg):
    version = policy(cfg)
    cur.execute("SELECT id FROM services WHERE name=%s", (name,))
    service = cur.fetchone()
    if not service:
        return 0
    sid = service["id"]
    cur.execute("""INSERT INTO ml_pipeline_progress(service_id,policy) VALUES (%s,%s)
                   ON CONFLICT DO NOTHING""", (sid, version))
    cur.execute("""SELECT last_poll,counters FROM ml_pipeline_progress
                   WHERE service_id=%s AND policy=%s FOR UPDATE SKIP LOCKED""", (sid, version))
    progress = cur.fetchone()
    if not progress:
        return 0
    fields = ["instance_metric", "count", "sum", "outcomes"]
    if cfg.get("sources"):
        fields.extend(["records", "fallback", "fetches"])
    names = ["up"] + [cfg[k] for k in fields]
    # Re-read the boundary poll. Counter identity and the unique key make retries safe.
    cur.execute("""WITH times AS (
                     SELECT DISTINCT collected_at FROM metrics WHERE service_id=%s AND name='up'
                     AND collected_at >= COALESCE(%s::timestamptz, '-infinity')
                     ORDER BY collected_at LIMIT 2000)
                   SELECT collected_at,name,value,labels FROM times JOIN metrics USING (collected_at)
                   WHERE service_id=%s AND name=ANY(%s) ORDER BY collected_at""",
                (sid, progress["last_poll"], sid, names))
    polls = {}
    for item in cur.fetchall():
        polls.setdefault(item["collected_at"], []).append((item["name"], item["value"], item["labels"]))
    count = 0
    state = progress["counters"]
    for when, samples in polls.items():
        for row in model.observations(samples, cfg, state):
            count += save(cur, sid, version, when, row)
    if polls:
        cur.execute("""UPDATE ml_pipeline_progress SET last_poll=%s,counters=%s
                       WHERE service_id=%s AND policy=%s""", (max(polls), Json(state), sid, version))
    return count


def run_batch(url):
    configs = profiles()
    if not configs:
        return 0
    with closing(psycopg2.connect(url, connect_timeout=5)) as db:
        total = 0
        for name, cfg in configs.items():
            with db, db.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute("SET LOCAL statement_timeout = '15s'")
                total += process(cur, name, cfg)
        return total


def read(cur, name, cfg, limit, anchor=None):
    sql = """SELECT w.observed_at,w.measurements,p.assessment FROM ml_pipeline_windows w
             JOIN services s ON s.id=w.service_id JOIN ml_pipeline_predictions p ON p.window_id=w.id
             WHERE s.name=%s AND w.policy=%s"""
    args = [name, policy(cfg)]
    if anchor:
        sql += " AND w.observed_at BETWEEN %s - interval '5 minutes' AND %s"
        args.extend([anchor, anchor])
    cur.execute(sql+" ORDER BY w.observed_at DESC,w.id DESC LIMIT %s", (*args, limit))
    return [dict(observed_at=r["observed_at"], measurements=r["measurements"], **r["assessment"])
            for r in cur.fetchall()]


def lookup(name, limit, anchor=None):
    cfg = profiles().get(name)
    if cfg is None:
        return None
    with closing(psycopg2.connect(os.environ["DATABASE_URL"], connect_timeout=3)) as db:
        db.set_session(readonly=True)
        with db.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SET LOCAL statement_timeout = '3s'")
            stages = read(cur, name, cfg, limit, anchor)
            result = dict(mode="pipeline_advisory", service=name, version=VERSION,
                          policy_sha256=policy(cfg), affects_incident=False,
                          status="observed" if stages else "no_stage_observation", stages=stages)
            if anchor is not None:
                return dict(result, context="Stage completions observed during the five minutes "
                                             "through detection. Timing alone cannot establish cause.")
            cur.execute("""SELECT p.last_poll FROM ml_pipeline_progress p JOIN services s ON s.id=p.service_id
                           WHERE s.name=%s AND p.policy=%s""", (name, policy(cfg)))
            progress = cur.fetchone()
            if not progress:
                return dict(result, status="pending")
            cur.execute("""SELECT w.stage, count(*) AS observations,
                                  count(*) FILTER (WHERE w.measurements->>'failed'='false') AS successful,
                                  max(w.observed_at) AS last_observed_at
                           FROM ml_pipeline_windows w JOIN services s ON s.id=w.service_id
                           WHERE s.name=%s AND w.policy=%s GROUP BY w.stage ORDER BY w.stage""",
                        (name, policy(cfg)))
            history = [dict(r, needed_for_minimum=max(0, model.MIN_HISTORY-r["successful"]),
                            needed_for_calibration=max(0, model.pipeline_robust.REQUIRED-r["successful"]))
                       for r in cur.fetchall()]
            return dict(result, last_processed_poll=progress["last_poll"], history=history,
                        minimum_history=model.MIN_HISTORY)


@router.get("/services/{service}/pipeline-anomalies")
def pipeline_history(service: str, limit: int = Query(default=10, ge=1, le=200)):
    """Read chronological assessments, newest first. Scores are not probabilities."""
    try:
        result = lookup(service, limit)
    except (KeyError, ValueError, OSError, yaml.YAMLError, psycopg2.Error) as exc:
        raise HTTPException(503, "Pipeline evidence unavailable") from exc
    if result is None:
        raise HTTPException(404, "No pipeline profile")
    return result
