"""Inject and label one isolated counter increase for the AIOps metric rule."""

from __future__ import annotations

import json
import os
import time
import urllib.request
import uuid
from contextlib import closing
from datetime import datetime

import psycopg2

SERVICE_NAME = "fault-lab-target"
METRIC_NAME = "scenario_errors_total"
INCIDENT_SOURCE = "threshold_metric_operational_errors"
LOOKBACK_SECONDS = 30
DETECTION_TIMEOUT_SECONDS = 45
RECOVERY_TIMEOUT_SECONDS = 90
POLL_SECONDS = 1


def _request_json(url: str, method: str = "GET", payload: dict | None = None) -> dict:
    body = None if payload is None else json.dumps(payload).encode("utf-8")
    headers = {} if body is None else {"Content-Type": "application/json"}
    request = urllib.request.Request(url, data=body, headers=headers, method=method)
    with urllib.request.urlopen(request, timeout=5) as response:
        return json.loads(response.read().decode("utf-8"))


def _db_connect():
    database_url = os.environ.get("DATABASE_URL")
    if not database_url:
        raise RuntimeError("DATABASE_URL is required")
    return psycopg2.connect(database_url)


def _fetchone(query: str, parameters: tuple = ()):
    with closing(_db_connect()) as connection:
        with connection.cursor() as cursor:
            cursor.execute(query, parameters)
            return cursor.fetchone()


def _wait_for_healthy_service_id() -> int:
    deadline = time.monotonic() + DETECTION_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        row = _fetchone(
            "SELECT id FROM services WHERE name = %s AND status = 'healthy'",
            (SERVICE_NAME,),
        )
        if row:
            return row[0]
        time.sleep(POLL_SECONDS)
    raise TimeoutError("Collector did not observe a healthy fault-lab baseline in time")


def _wait_for_metric_baseline(service_id: int) -> None:
    deadline = time.monotonic() + DETECTION_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        row = _fetchone(
            """SELECT COUNT(*) FROM metrics
               WHERE service_id = %s AND name = %s
                 AND collected_at >= NOW() - (%s * INTERVAL '1 second')""",
            (service_id, METRIC_NAME, LOOKBACK_SECONDS),
        )
        if row and row[0] >= 2:
            return
        time.sleep(POLL_SECONDS)
    raise TimeoutError("Collector did not capture two baseline counter samples in time")


def _active_incident(service_id: int) -> int | None:
    row = _fetchone(
        """SELECT id FROM incidents
           WHERE service_id = %s AND source = %s
             AND status IN ('open', 'acknowledged')
           ORDER BY id DESC LIMIT 1""",
        (service_id, INCIDENT_SOURCE),
    )
    return row[0] if row else None


def _wait_for_open_incident(service_id: int) -> int | None:
    deadline = time.monotonic() + DETECTION_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        incident_id = _active_incident(service_id)
        if incident_id is not None:
            return incident_id
        time.sleep(POLL_SECONDS)
    return None


def _wait_for_resolution(incident_id: int) -> bool:
    deadline = time.monotonic() + RECOVERY_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        row = _fetchone("SELECT status FROM incidents WHERE id = %s", (incident_id,))
        if row is None:
            return False
        if row[0] == "resolved":
            return True
        time.sleep(POLL_SECONDS)
    return False


def _record_label(
    run_id: str,
    service_id: int,
    event_time: datetime,
    incident_id: int | None,
    resolved: bool,
) -> int:
    if incident_id is None:
        notes = "Controlled counter increment injected; metric incident was not observed before timeout."
    else:
        notes = (
            f"Controlled counter increment injected; incident_id={incident_id}; "
            f"detected=true; resolved={str(resolved).lower()}."
        )
    with closing(_db_connect()) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                """INSERT INTO fault_labels
                   (run_id, scenario, service_id, incident_id, fault_type,
                    start_time, end_time, notes)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                   RETURNING id""",
                (
                    run_id,
                    "controlled_metric_counter_increase",
                    service_id,
                    incident_id,
                    "operational_error_counter_increase",
                    event_time,
                    event_time,
                    notes,
                ),
            )
            label_id = cursor.fetchone()[0]
        connection.commit()
        return label_id


def main() -> int:
    target_url = os.getenv("TARGET_URL", "http://fault-target:9105").rstrip("/")
    run_id = str(uuid.uuid4())
    service_id = _wait_for_healthy_service_id()

    if _active_incident(service_id) is not None:
        raise RuntimeError(
            "A fault-lab metric incident is already active; wait for its lookback window to clear"
        )
    _wait_for_metric_baseline(service_id)

    result = _request_json(
        f"{target_url}/__scenario__/metric-increase",
        method="POST",
        payload={"action": "increment"},
    )
    event_time = datetime.fromisoformat(result["changed_at"])
    print(
        f"Incremented {METRIC_NAME} to {result['value']}. run_id={run_id}",
        flush=True,
    )

    incident_id = _wait_for_open_incident(service_id)
    resolved = _wait_for_resolution(incident_id) if incident_id is not None else False
    label_id = _record_label(run_id, service_id, event_time, incident_id, resolved)

    if incident_id is None:
        print(
            f"Recorded fault_labels.id={label_id}; metric incident was not observed "
            f"within {DETECTION_TIMEOUT_SECONDS}s.",
            flush=True,
        )
        return 1

    print(
        f"Recorded fault_labels.id={label_id}; incident_id={incident_id}; "
        f"detected=true; resolved={str(resolved).lower()}; run_id={run_id}",
        flush=True,
    )
    return 0 if resolved else 2


if __name__ == "__main__":
    raise SystemExit(main())
