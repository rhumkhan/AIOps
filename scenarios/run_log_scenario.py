"""Send and label a controlled OTLP error-log burst for the AIOps log rule."""

from __future__ import annotations

import os
import time
import urllib.request
import uuid
from contextlib import closing
from datetime import datetime, timezone

import psycopg2
from opentelemetry.proto.collector.logs.v1.logs_service_pb2 import ExportLogsServiceRequest

SERVICE_NAME = "fault-lab-target"
RULE_NAME = "controlled_error_burst"
INCIDENT_SOURCE = f"threshold_log_{RULE_NAME}"
DETECTION_TIMEOUT_SECONDS = 45
RECOVERY_TIMEOUT_SECONDS = 60
POLL_SECONDS = 1
RECORD_COUNT = 3


def _attribute(attributes, key: str, value: str) -> None:
    attribute = attributes.add()
    attribute.key = key
    attribute.value.string_value = value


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


def _wait_for_service_id() -> int:
    deadline = time.monotonic() + DETECTION_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        row = _fetchone("SELECT id FROM services WHERE name = %s", (SERVICE_NAME,))
        if row:
            return row[0]
        time.sleep(POLL_SECONDS)
    raise TimeoutError("Fault-lab collector did not register the target service")


def _wait_for_api() -> None:
    endpoint = os.getenv("OTLP_LOGS_URL", "http://api:8000/v1/logs")
    health_url = endpoint.removesuffix("/v1/logs") + "/health"
    deadline = time.monotonic() + DETECTION_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(health_url, timeout=3):
                return
        except Exception:
            time.sleep(POLL_SECONDS)
    raise TimeoutError("AIOps API did not become reachable in time")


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


def _send_log_batch(run_id: str) -> tuple[datetime, datetime]:
    request = ExportLogsServiceRequest()
    resource_logs = request.resource_logs.add()
    _attribute(resource_logs.resource.attributes, "service.name", SERVICE_NAME)
    _attribute(resource_logs.resource.attributes, "aiops.scenario.run_id", run_id)
    scope_logs = resource_logs.scope_logs.add()
    scope_logs.scope.name = "aiops-controlled-fault-lab"

    first_timestamp_ns = time.time_ns()
    for index in range(RECORD_COUNT):
        record = scope_logs.log_records.add()
        record.time_unix_nano = first_timestamp_ns + index * 1_000_000
        record.severity_number = 17  # OTLP ERROR
        record.severity_text = "ERROR"
        record.body.string_value = (
            f"[AIOPS-FAULT-LAB] controlled error record {index + 1}/{RECORD_COUNT}; "
            f"run_id={run_id}"
        )
        _attribute(record.attributes, "aiops.scenario.run_id", run_id)

    endpoint = os.getenv("OTLP_LOGS_URL", "http://api:8000/v1/logs")
    http_request = urllib.request.Request(
        endpoint,
        data=request.SerializeToString(),
        headers={"Content-Type": "application/x-protobuf"},
        method="POST",
    )
    with urllib.request.urlopen(http_request, timeout=10) as response:
        if response.status != 200:
            raise RuntimeError(f"AIOps returned HTTP {response.status}")

    first_time = datetime.fromtimestamp(first_timestamp_ns / 1_000_000_000, timezone.utc)
    last_time = datetime.fromtimestamp(
        (first_timestamp_ns + (RECORD_COUNT - 1) * 1_000_000) / 1_000_000_000,
        timezone.utc,
    )
    return first_time, last_time


def _record_label(
    run_id: str,
    service_id: int,
    start_time: datetime,
    end_time: datetime,
    incident_id: int | None,
    resolved: bool,
) -> int:
    if incident_id is None:
        notes = "Controlled OTLP error-log burst sent; matching incident was not observed before timeout."
    else:
        notes = (
            f"Sent {RECORD_COUNT} controlled OTLP error logs; incident_id={incident_id}; "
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
                    "controlled_error_log_burst",
                    service_id,
                    incident_id,
                    "repeated_error_logs",
                    start_time,
                    end_time,
                    notes,
                ),
            )
            label_id = cursor.fetchone()[0]
        connection.commit()
        return label_id


def main() -> int:
    run_id = str(uuid.uuid4())
    _wait_for_api()
    service_id = _wait_for_service_id()
    if _active_incident(service_id) is not None:
        raise RuntimeError("A fault-lab log incident is already active; wait for it to resolve")

    start_time, end_time = _send_log_batch(run_id)
    print(f"Sent {RECORD_COUNT} controlled OTLP error logs. run_id={run_id}", flush=True)

    incident_id = _wait_for_open_incident(service_id)
    resolved = _wait_for_resolution(incident_id) if incident_id is not None else False
    label_id = _record_label(
        run_id, service_id, start_time, end_time, incident_id, resolved
    )

    if incident_id is None:
        print(
            f"Recorded fault_labels.id={label_id}; log incident was not observed "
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
