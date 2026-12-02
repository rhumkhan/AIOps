"""Inject and label one isolated health failure for the AIOps availability rule."""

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
INCIDENT_SOURCE = "threshold_availability"
TIMEOUT_SECONDS = 45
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
    deadline = time.monotonic() + TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        row = _fetchone(
            "SELECT id FROM services WHERE name = %s AND status = 'healthy'",
            (SERVICE_NAME,),
        )
        if row:
            return row[0]
        time.sleep(POLL_SECONDS)
    raise TimeoutError("Collector did not observe a healthy fault-lab baseline in time")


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
    deadline = time.monotonic() + TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        incident_id = _active_incident(service_id)
        if incident_id is not None:
            return incident_id
        time.sleep(POLL_SECONDS)
    return None


def _wait_for_resolution(incident_id: int) -> bool:
    deadline = time.monotonic() + TIMEOUT_SECONDS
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
    start_time: datetime,
    end_time: datetime,
    incident_id: int | None,
    resolved: bool,
) -> int:
    if incident_id is None:
        notes = "Controlled health failure injected; availability incident was not observed before timeout."
    else:
        notes = (
            f"Controlled health failure injected; incident_id={incident_id}; "
            f"detected=true; recovered={str(resolved).lower()}."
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
                    "controlled_health_unhealthy",
                    service_id,
                    incident_id,
                    "health_check_failure",
                    start_time,
                    end_time,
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
            "A fault-lab availability incident is already active; wait for recovery before another run"
        )

    health = _request_json(f"{target_url}/health")
    if health.get("status") != "ok":
        raise RuntimeError("Fault-lab target must be healthy before the scenario starts")

    fault_active = False
    incident_id: int | None = None
    resolved = False
    start_time: datetime | None = None
    end_time: datetime | None = None

    try:
        # Set this before the request so recovery is attempted even if the
        # target changes state but the HTTP response is interrupted.
        fault_active = True
        started = _request_json(
            f"{target_url}/__scenario__/availability",
            method="POST",
            payload={"action": "fail"},
        )
        start_time = datetime.fromisoformat(started["changed_at"])
        print(f"Injected health failure. run_id={run_id}", flush=True)

        incident_id = _wait_for_open_incident(service_id)
    finally:
        if fault_active:
            recovered = _request_json(
                f"{target_url}/__scenario__/availability",
                method="POST",
                payload={"action": "recover"},
            )
            end_time = datetime.fromisoformat(recovered["changed_at"])

    if start_time is None or end_time is None:
        raise RuntimeError("Scenario did not complete; no fault label was written")

    if incident_id is not None:
        resolved = _wait_for_resolution(incident_id)
    label_id = _record_label(run_id, service_id, start_time, end_time, incident_id, resolved)

    if incident_id is None:
        print(
            f"Recorded fault_labels.id={label_id}; detector did not open an incident within {TIMEOUT_SECONDS}s.",
            flush=True,
        )
        return 1

    print(
        f"Recorded fault_labels.id={label_id}; incident_id={incident_id}; "
        f"detected=true; recovered={str(resolved).lower()}; run_id={run_id}",
        flush=True,
    )
    return 0 if resolved else 2


if __name__ == "__main__":
    raise SystemExit(main())
