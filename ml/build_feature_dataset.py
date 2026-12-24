"""Build versioned, leakage-aware feature rows from labeled fault runs."""

from __future__ import annotations

import math
import os
import statistics
from collections import Counter, defaultdict
from contextlib import closing
from datetime import timedelta

import psycopg2
from psycopg2.extras import Json

FEATURE_VERSION = "v2"
LOOKBACK_SECONDS = 30
SERVICE_NAME = os.getenv("FEATURE_SERVICE_NAME", "fault-lab-target")
LOG_LEVELS = ("DEBUG", "INFO", "WARN", "ERROR", "FATAL")


def _connect():
    database_url = os.getenv("DATABASE_URL")
    if not database_url:
        raise RuntimeError("DATABASE_URL is required")
    return psycopg2.connect(database_url)


def _load_labels(cursor) -> list[dict]:
    cursor.execute(
        """SELECT f.id, f.run_id, f.service_id, f.incident_id, f.fault_type,
                  i.detected_at
           FROM fault_labels f
           JOIN services s ON s.id = f.service_id
           JOIN incidents i ON i.id = f.incident_id
           WHERE s.name = %s AND f.scenario <> 'controlled_request_incomplete'
             AND (f.scenario <> 'controlled_request_v2'
                  OR f.end_time BETWEEN f.start_time + interval '150 seconds'
                                    AND f.start_time + interval '165 seconds')
           ORDER BY i.detected_at, f.id""",
        (SERVICE_NAME,),
    )
    return [
        {
            "fault_label_id": row[0],
            "run_id": row[1],
            "service_id": row[2],
            "incident_id": row[3],
            "label": row[4],
            "window_end": row[5],
            "window_start": row[5] - timedelta(seconds=LOOKBACK_SECONDS),
        }
        for row in cursor.fetchall()
    ]


def _make_features(cursor, row: dict) -> tuple[dict[str, float], int, int, int]:
    cursor.execute(
        """SELECT name, value
           FROM metrics
           WHERE service_id = %s AND collected_at >= %s AND collected_at <= %s
           ORDER BY name, collected_at, id""",
        (row["service_id"], row["window_start"], row["window_end"]),
    )
    series: dict[str, list[float]] = defaultdict(list)
    metric_sample_count = 0
    for name, value in cursor.fetchall():
        number = float(value)
        if math.isfinite(number):
            series[name].append(number)
            metric_sample_count += 1

    features: dict[str, float] = {
        "metrics.sample_count": float(metric_sample_count),
        "metrics.distinct_names": float(len(series)),
    }
    counter_reset_count = 0
    for name, values in series.items():
        prefix = f"metric.{name}"
        features[f"{prefix}.sample_count"] = float(len(values))
        if name.endswith("_total"):
            increase = 0.0
            for previous, current in zip(values, values[1:]):
                if current < previous:
                    counter_reset_count += 1
                    increase += current
                else:
                    increase += current - previous
            features[f"{prefix}.increase"] = increase
            continue

        features[f"{prefix}.mean"] = statistics.fmean(values)
        features[f"{prefix}.min"] = min(values)
        features[f"{prefix}.max"] = max(values)
        features[f"{prefix}.first"] = values[0]
        features[f"{prefix}.last"] = values[-1]
        features[f"{prefix}.delta"] = values[-1] - values[0]
        features[f"{prefix}.stddev"] = statistics.pstdev(values)

    cursor.execute(
        """SELECT level, COUNT(*)
           FROM logs
           WHERE service_id = %s AND occurred_at >= %s AND occurred_at <= %s
           GROUP BY level""",
        (row["service_id"], row["window_start"], row["window_end"]),
    )
    log_counts = Counter({level: 0 for level in LOG_LEVELS})
    log_counts.update({level: count for level, count in cursor.fetchall()})
    log_record_count = sum(log_counts.values())
    features["logs.total_count"] = float(log_record_count)
    for level in LOG_LEVELS:
        features[f"logs.level_{level.lower()}_count"] = float(log_counts[level])

    return features, metric_sample_count, log_record_count, counter_reset_count


def _assign_split_groups(rows: list[dict]) -> None:
    """Keep temporally overlapping feature windows in the same evaluation group."""
    by_service: dict[int, list[dict]] = defaultdict(list)
    for row in rows:
        by_service[row["service_id"]].append(row)

    for service_rows in by_service.values():
        service_rows.sort(key=lambda item: (item["window_start"], item["window_end"]))
        cluster: list[dict] = []
        cluster_end = None

        def save_cluster() -> None:
            if not cluster:
                return
            first_run_id = cluster[0]["run_id"]
            group_id = first_run_id if len(cluster) == 1 else f"overlap:{first_run_id}"
            for member in cluster:
                member["split_group_id"] = group_id

        for row in service_rows:
            if cluster and row["window_start"] <= cluster_end:
                cluster.append(row)
                cluster_end = max(cluster_end, row["window_end"])
            else:
                save_cluster()
                cluster = [row]
                cluster_end = row["window_end"]
        save_cluster()


def _write_rows(cursor, rows: list[dict]) -> None:
    cursor.executemany(
        """INSERT INTO ml_feature_windows
           (fault_label_id, run_id, service_id, incident_id, label,
            feature_version, split_group_id, window_start, window_end,
            features, metric_sample_count, log_record_count, counter_reset_count)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
           ON CONFLICT (fault_label_id, feature_version) DO UPDATE SET
             run_id = EXCLUDED.run_id,
             service_id = EXCLUDED.service_id,
             incident_id = EXCLUDED.incident_id,
             label = EXCLUDED.label,
             split_group_id = EXCLUDED.split_group_id,
             window_start = EXCLUDED.window_start,
             window_end = EXCLUDED.window_end,
             features = EXCLUDED.features,
             metric_sample_count = EXCLUDED.metric_sample_count,
             log_record_count = EXCLUDED.log_record_count,
             counter_reset_count = EXCLUDED.counter_reset_count,
             created_at = NOW()""",
        [
            (
                row["fault_label_id"], row["run_id"], row["service_id"],
                row["incident_id"], row["label"], FEATURE_VERSION,
                row["split_group_id"], row["window_start"], row["window_end"],
                Json(row["features"]), row["metric_sample_count"],
                row["log_record_count"], row["counter_reset_count"],
            )
            for row in rows
        ],
    )


def main() -> int:
    with closing(_connect()) as connection:
        with connection.cursor() as cursor:
            labels = _load_labels(cursor)
            for row in labels:
                features, metric_count, log_count, reset_count = _make_features(cursor, row)
                row["features"] = features
                row["metric_sample_count"] = metric_count
                row["log_record_count"] = log_count
                row["counter_reset_count"] = reset_count
            _assign_split_groups(labels)
            _write_rows(cursor, labels)
        connection.commit()

    print(
        f"Prepared {len(labels)} {FEATURE_VERSION} feature rows for "
        f"{SERVICE_NAME}; lookback={LOOKBACK_SECONDS}s."
    )
    print("Feature inputs are numeric metric summaries and log severity counts only.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
