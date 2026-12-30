"""Offline diagnosis with clean controls, an unsupported case and held-out fault types."""

import json
import math
from collections import Counter
from contextlib import closing
from datetime import timedelta

import joblib
import numpy as np
import psycopg2
from psycopg2.extras import RealDictCursor
from sklearn.ensemble import RandomForestClassifier

from api.diagnosis import profile_for, request_minutes
from api.operational_evidence import COUNTERS, GAUGES
from api.request_features import EXTENDED_METRICS, MIN_SCORE, outside_range
from api.run_local import local_database_url
from .evaluate_diversity_lab import OUTPUT, SIGNAL_LABEL
from .evaluate_search_lab import CONTROL, validate as validate_search
from .train_diversity_model import audit, splits

SCHEMA = "selective_request_v1"
HEALTHY = "healthy"
UNKNOWN = "insufficient_evidence"
UNSUPPORTED = "simulated delivery delay"
SUPPORTED = set(SIGNAL_LABEL.values())
COLUMNS = ("latency_change", "error_change", "server_error_change", "client_error_change",
           "database_share", "cpu_share", "dependency_error_change", "buffer_change",
           *(f"{name}.per_request" for name in COUNTERS))
MINUTE = timedelta(minutes=1)


def vector(reference, observed, *, counter_start=None):
    """Use the weaker of two consecutive changes. Only telemetry enters the vector."""
    if len(observed) != 2:
        raise ValueError("Expected two observation minutes")
    required = set(EXTENDED_METRICS + GAUGES + COUNTERS)
    rows = [reference, *observed]
    for r in rows:
        if not required <= r.keys() or any(not math.isfinite(r[k]) or r[k] < 0 for k in required):
            raise ValueError("Missing or invalid measurement")
        if r["request_rate"] <= 0 or r["latency_seconds"] <= 0:
            raise ValueError("No traffic or latency")
        if any(r[k] > 1 for k in required if k.endswith(("_error_rate", "_ratio")) or k == "error_rate"):
            raise ValueError("Invalid fraction")
    changes = []
    prev = reference if counter_start is None else counter_start
    if any(not math.isfinite(prev.get(k, -1)) or prev.get(k, -1) < reference[k] for k in COUNTERS):
        raise ValueError("Missing counter or counter reset before observations")
    for row in observed:
        def rise(key):
            return max(0., row[key] - reference[key])

        latency = row["latency_seconds"]
        counters = [row[k]-prev[k] for k in COUNTERS]
        if min(counters) < 0:
            raise ValueError("Counter reset inside window")
        changes.append([rise("latency_seconds")/latency, rise("error_rate"),
                        rise("server_error_rate"), rise("client_error_rate"),
                        rise("database_duration_seconds")/latency, rise("handler_cpu_seconds")/latency,
                        rise("dependency_error_rate"), rise("buffer_usage_ratio"),
                        *(v/(60*row["request_rate"]) for v in counters)])
        prev = row
    return np.min(changes, axis=0)


def extract(cur, row):
    start = row["start_time"]
    anchor = row["detected_at"] or start
    if not start <= anchor <= start+timedelta(seconds=30):
        raise ValueError("Incident anchor outside expected detection interval")
    cur.execute("""SELECT EXISTS (SELECT FROM incidents WHERE service_id=%s
                   AND detected_at < %s AND (resolved_at IS NULL OR resolved_at > %s)) AS busy,
                   EXISTS (SELECT FROM metrics WHERE service_id=%s AND name='up' AND value=0
                   AND collected_at >= %s AND collected_at < %s) AS outage""",
                (row["service_id"], start, start-4*MINUTE, row["service_id"], start-4*MINUTE, anchor+2*MINUTE))
    if any(cur.fetchone().values()):
        raise ValueError("Unclean reference or failed scrape")
    mapping, timings = profile_for(row["service"])
    labels = {}

    def samples(t, count):
        selected, _, problems = request_minutes(cur, row["service_id"], t, t+count*MINUTE,
                                                 mapping, count, labels=labels, timings=timings)
        if problems:
            raise ValueError(problems)
        return selected

    prior = samples(start-4*MINUTE, 3)
    # The reference is separated from detection by a guard minute. Start
    # cumulative deltas at the last pre-anchor poll, not at the reference.
    counter_start = samples(anchor-MINUTE, 1)[0]
    current = samples(anchor, 2)
    return vector(prior[0], prior[1:]), vector(prior[-1], current, counter_start=counter_start)


def dataset(cur, labels):
    cur.execute("""SELECT f.id, f.service_id, s.name AS service, f.start_time, i.detected_at,
                         f.fault_type, f.run_id, f.incident_id
                   FROM fault_labels f JOIN services s ON s.id=f.service_id
                   JOIN incidents i ON i.id=f.incident_id AND i.service_id=s.id
                   WHERE f.scenario='controlled_diversity_v1' AND f.id=ANY(%s)""",
                ([int(r["fault_label_id"]) for r in labels],))
    indexed = {r["id"]: r for r in cur.fetchall()}
    pairs = []
    for label in labels:
        r = indexed.get(int(label["fault_label_id"]))
        if not r or (r["run_id"], r["service"], r["fault_type"], r["incident_id"]) != (
                label["split_group_id"], label["service"], label["label"], int(label["incident_id"])):
            raise ValueError("Training database does not match the audited batch")
        pairs.append(extract(cur, r))
    return np.asarray(pairs)


def training_rows(pairs, truth, indices):
    # Keep the same run's reference and incident together. No IDs or labels in x.
    x = pairs[indices].reshape(-1, len(COLUMNS))
    y = [k for i in indices for k in (HEALTHY, UNKNOWN if truth[i] == UNSUPPORTED else truth[i])]
    return x, y


def fit(pairs, truth, indices):
    x, y = training_rows(pairs, truth, indices)
    model = RandomForestClassifier(n_estimators=80, random_state=42, class_weight="balanced", n_jobs=1)
    return dict(model=model.fit(x, y), lower=x.min(0), upper=x.max(0), columns=COLUMNS,
                schema=SCHEMA, offline_only=True)


def decide(bundle, x):
    if x.shape != (len(COLUMNS),) or not np.isfinite(x).all():
        raise ValueError("Invalid input vector")
    model = bundle["model"]
    p = model.predict_proba([x])[0]
    return apply_checks(bundle, x, p)


def apply_checks(bundle, x, p):
    first, score = str(bundle["model"].classes_[p.argmax()]), float(p.max())
    flags = outside_range(x, bundle["lower"], bundle["upper"], COLUMNS)
    decision = UNKNOWN if flags or score < MIN_SCORE else first
    return dict(first=first, score=score, outside_range=flags, decision=decision,
                cause=decision if decision in SUPPORTED else None)


def evaluate(pairs, labels):
    truth = [r["label"] for r in labels]
    cases = [None]*len(labels)
    for train, test in splits(labels, hold_handler=True):
        bundle = fit(pairs, truth, train)
        for i in test:
            actual = truth[i]
            control, incident = (decide(bundle, x) for x in pairs[i])
            record = dict(run=labels[i]["split_group_id"], service=labels[i]["service"], truth=actual,
                          control=control, incident=incident)
            if actual in SUPPORTED:
                # Withhold the entire class, including its paired controls.
                subset = [j for j in train if truth[j] != actual]
                unknown = fit(pairs, truth, subset)
                record["excluded_class"] = decide(unknown, pairs[i, 1])
            cases[i] = record
    return cases


def summarize(cases):
    known = [r for r in cases if r["truth"] in SUPPORTED]
    unknown = [r["excluded_class"] for r in known]
    proxy = [r["incident"] for r in cases if r["truth"] == UNSUPPORTED]
    controls = [r["control"] for r in cases]
    return dict(controls=len(controls), healthy=sum(p["decision"] == HEALTHY for p in controls),
                healthy_false_causes=sum(p["cause"] is not None for p in controls),
                known=len(known), correct=sum(r["incident"]["cause"] == r["truth"] for r in known),
                wrong=sum(r["incident"]["cause"] not in (None, r["truth"]) for r in known),
                known_as_healthy=sum(r["incident"]["decision"] == HEALTHY for r in known),
                unsupported_examples=len(proxy), unsupported_withheld=sum(p["decision"] == UNKNOWN for p in proxy),
                excluded_out_of_range=sum(bool(p["outside_range"]) for p in unknown),
                excluded=len(unknown), excluded_withheld=sum(p["decision"] == UNKNOWN for p in unknown),
                excluded_false_causes=sum(p["cause"] is not None for p in unknown),
                excluded_as_healthy=sum(p["decision"] == HEALTHY for p in unknown))


def search_replay(cur, bundle):
    cur.execute("""SELECT f.run_id, f.service_id, s.name AS service, f.fault_type, f.start_time,
                          f.end_time, f.incident_id, i.detected_at
                   FROM fault_labels f JOIN services s ON s.id=f.service_id
                   LEFT JOIN incidents i ON i.id=f.incident_id AND i.service_id=s.id
                   WHERE f.scenario='controlled_search_v1' ORDER BY f.run_id, f.id""")
    groups = {}
    for r in cur.fetchall():
        groups.setdefault(r["run_id"], []).append(r)
    results = []
    for run, group in groups.items():
        validate_search(group)
        if run in bundle["runs"]:
            raise ValueError("Search run leaked into training")
        for r in group:
            _, x = extract(cur, r)
            results.append(dict(run=run, truth=r["fault_type"], incident=r["incident_id"],
                                expected=HEALTHY if r["fault_type"] == CONTROL else
                                (r["fault_type"] if r["fault_type"] in SUPPORTED else UNKNOWN),
                                **decide(bundle, x)))
    return results


def main():
    _, labels, _ = audit(OUTPUT, "diversity_batch_rotation_v1")
    with closing(psycopg2.connect(local_database_url())) as db:
        db.set_session(readonly=True, isolation_level="REPEATABLE READ")
        with db.cursor(cursor_factory=RealDictCursor) as cur:
            pairs = dataset(cur, labels)
        db.commit()
        print(f"Validated {len(pairs)} paired controls and faults", flush=True)
        cases = evaluate(pairs, labels)
        truth = [r["label"] for r in labels]
        bundle = fit(pairs, truth, np.arange(len(labels)))
        bundle["runs"] = sorted({r["split_group_id"] for r in labels})
        with db.cursor(cursor_factory=RealDictCursor) as cur:
            search = search_replay(cur, bundle)
    summary = summarize(cases)
    report = dict(schema=SCHEMA, groups=len(bundle["runs"]), distribution=dict(Counter(truth)),
                  summary=summary, search=search, cases=cases)
    (OUTPUT/f"{SCHEMA}.json").write_text(json.dumps(report, indent=2, allow_nan=False), encoding="utf8")
    joblib.dump(bundle, OUTPUT/f"{SCHEMA}_offline.joblib")
    print(summary)
    for r in search:
        print(r["truth"], r["first"], r["decision"], r["outside_range"])


if __name__ == "__main__":
    main()
