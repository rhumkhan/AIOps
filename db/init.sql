-- ==============================================================
-- AIOps Platform — Database Schema
-- ==============================================================
-- Design principles (from PROJECT_RULES.md):
--   1. Store raw telemetry first; derive features/incidents later.
--   2. Ground truth lives in fault_labels, written by our own
--      fault-injection scenarios.
--   3. The platform never imports app code. Services are registered
--      via YAML and tracked here at runtime.
-- ==============================================================


-- ── 1. services ─────────────────────────────────────────
-- Runtime state of each monitored application.
-- The YAML registry (registry/services.yaml) declares *intent*
-- ("monitor this service at this URL"). This table tracks *reality*
-- ("when did we last hear from it? is it healthy?").

CREATE TABLE services (
    id              SERIAL          PRIMARY KEY,
    name            TEXT            NOT NULL UNIQUE,     -- matches registry key, e.g. "sentinel"
    base_url        TEXT            NOT NULL,            -- where to reach it, e.g. "http://sentinel:8000"
    status          TEXT            NOT NULL DEFAULT 'unknown'
                                   CHECK (status IN ('healthy', 'unhealthy', 'unknown')),
    registered_at   TIMESTAMPTZ     NOT NULL DEFAULT NOW(),
    last_seen_at    TIMESTAMPTZ                          -- NULL until first successful poll
);

COMMENT ON TABLE  services              IS 'Runtime state of each monitored application.';
COMMENT ON COLUMN services.name         IS 'Unique service identifier, matches the key in registry/services.yaml.';
COMMENT ON COLUMN services.base_url     IS 'Root URL the collector uses to reach /metrics and /health.';
COMMENT ON COLUMN services.status       IS 'Last-known health: healthy | unhealthy | unknown.';
COMMENT ON COLUMN services.last_seen_at IS 'Timestamp of the last successful health-check response.';


-- ── 2. metrics ──────────────────────────────────────────
-- Raw numeric telemetry scraped from Prometheus /metrics endpoints.
-- One row per (service, metric name, label set, scrape instant).
-- BIGSERIAL because metrics are high-volume: many metrics × many
-- services × scrapes every 15–60 seconds.

CREATE TABLE metrics (
    id              BIGSERIAL       PRIMARY KEY,
    service_id      INTEGER         NOT NULL REFERENCES services (id),
    name            TEXT            NOT NULL,            -- canonical metric name, e.g. "http_requests_total"
    value           DOUBLE PRECISION NOT NULL,           -- the numeric value at this instant
    labels          JSONB           NOT NULL DEFAULT '{}',  -- Prometheus label set, e.g. {"method":"GET","status":"200"}
    collected_at    TIMESTAMPTZ     NOT NULL DEFAULT NOW()  -- when the platform scraped this value
);

CREATE INDEX idx_metrics_service_time ON metrics (service_id, collected_at);
CREATE INDEX idx_metrics_name         ON metrics (name);

COMMENT ON TABLE  metrics               IS 'Raw numeric telemetry scraped from /metrics endpoints.';
COMMENT ON COLUMN metrics.name          IS 'Canonical metric name from docs/telemetry-contract.md.';
COMMENT ON COLUMN metrics.labels        IS 'Prometheus label key-value pairs stored as JSONB for flexible querying.';
COMMENT ON COLUMN metrics.collected_at  IS 'Scrape timestamp (platform clock, not the app clock).';


-- Raw OTLP request batches are retained losslessly. Signal-specific parsing
-- and derived/query-friendly records are separate processing stages.
CREATE TABLE otel_payloads (
    id              BIGSERIAL       PRIMARY KEY,
    signal          TEXT            NOT NULL CHECK (signal IN ('traces', 'metrics', 'logs')),
    content_type    TEXT            NOT NULL,
    payload         BYTEA           NOT NULL,
    payload_sha256  CHAR(64)        NOT NULL,
    resources       JSONB           NOT NULL DEFAULT '[]',
    service_names   TEXT[]          NOT NULL DEFAULT '{}',
    record_count    INTEGER         NOT NULL CHECK (record_count >= 0),
    received_at     TIMESTAMPTZ     NOT NULL DEFAULT NOW()
);

CREATE INDEX idx_otel_payloads_signal_time ON otel_payloads (signal, received_at);
CREATE INDEX idx_otel_payloads_service_names ON otel_payloads USING GIN (service_names);
CREATE INDEX idx_otel_payloads_resources ON otel_payloads USING GIN (resources);

COMMENT ON TABLE otel_payloads IS 'Lossless raw OTLP/HTTP protobuf batches, before normalization or incident analysis.';
COMMENT ON COLUMN otel_payloads.service_names IS 'service.name values extracted from each batch resource for lookup.';
COMMENT ON COLUMN otel_payloads.record_count IS 'Spans, metric data points, or log records in the batch.';


-- ── 3. logs ─────────────────────────────────────────────
-- Raw log / event entries received as JSON from monitored services.
-- Two timestamps: occurred_at (when the app says it happened) vs.
-- collected_at (when we ingested it). The difference matters for
-- incident correlation under network delays.

CREATE TABLE logs (
    id              BIGSERIAL       PRIMARY KEY,
    service_id      INTEGER         NOT NULL REFERENCES services (id),
    level           TEXT            NOT NULL
                                   CHECK (level IN ('DEBUG', 'INFO', 'WARN', 'ERROR', 'FATAL')),
    message         TEXT            NOT NULL,            -- the log line or event summary
    metadata        JSONB           NOT NULL DEFAULT '{}',  -- additional structured fields from the event
    occurred_at     TIMESTAMPTZ     NOT NULL,            -- when the event happened (source clock)
    collected_at    TIMESTAMPTZ     NOT NULL DEFAULT NOW()  -- when we ingested it (platform clock)
);

CREATE INDEX idx_logs_service_time ON logs (service_id, occurred_at);
CREATE INDEX idx_logs_level        ON logs (level);

COMMENT ON TABLE  logs                IS 'Raw log and event entries from monitored services.';
COMMENT ON COLUMN logs.level          IS 'Severity: DEBUG | INFO | WARN | ERROR | FATAL.';
COMMENT ON COLUMN logs.metadata       IS 'Structured fields beyond message, e.g. {"trace_id":"abc","user_id":42}.';
COMMENT ON COLUMN logs.occurred_at    IS 'Event timestamp reported by the source application.';
COMMENT ON COLUMN logs.collected_at   IS 'Ingestion timestamp on the platform clock.';


-- ── 4. incidents ────────────────────────────────────────
-- Detected incidents, derived from metrics and/or logs.
-- This is a "derived" table — it never holds raw telemetry.
-- Status tracks the human-in-the-loop lifecycle:
--   open → acknowledged → resolved.

CREATE TABLE incidents (
    id              SERIAL          PRIMARY KEY,
    service_id      INTEGER         NOT NULL REFERENCES services (id),
    title           TEXT            NOT NULL,            -- short summary, e.g. "CPU > 90 % for 5 min"
    description     TEXT,                                -- longer explanation with evidence
    probable_root_cause TEXT,                             -- hypothesis grounded in available evidence
    impact_assessment   TEXT,                             -- likely user impact if unresolved
    recommended_action  TEXT,                             -- human-reviewed next step
    evidence        JSONB           NOT NULL DEFAULT '{}', -- observations that support the incident
    severity        TEXT            NOT NULL
                                   CHECK (severity IN ('critical', 'high', 'medium', 'low')),
    status          TEXT            NOT NULL DEFAULT 'open'
                                   CHECK (status IN ('open', 'acknowledged', 'resolved')),
    source          TEXT            NOT NULL,            -- what detected it, e.g. "threshold_cpu", "ml_anomaly"
    detected_at     TIMESTAMPTZ     NOT NULL DEFAULT NOW(),
    acknowledged_at TIMESTAMPTZ,                         -- NULL until a human acknowledges
    resolved_at     TIMESTAMPTZ                          -- NULL until resolved
);

CREATE INDEX idx_incidents_service  ON incidents (service_id);
CREATE INDEX idx_incidents_status   ON incidents (status);

COMMENT ON TABLE  incidents                  IS 'Incidents derived from telemetry analysis (threshold or ML).';
COMMENT ON COLUMN incidents.title            IS 'One-line summary suitable for alerts and dashboards.';
COMMENT ON COLUMN incidents.severity         IS 'Impact level: critical | high | medium | low.';
COMMENT ON COLUMN incidents.status           IS 'Lifecycle stage: open → acknowledged → resolved.';
COMMENT ON COLUMN incidents.source           IS 'Detection method that created this incident.';
COMMENT ON COLUMN incidents.acknowledged_at  IS 'Set when a human reviews and accepts the incident.';


-- ── 5. fault_labels ─────────────────────────────────────
-- Ground truth written by our own fault-injection scenarios.
-- Used to evaluate detection accuracy: did the platform detect the
-- fault, and did it rank the correct root cause?
-- run_id groups labels from the same injection run, supporting the
-- rule "split data by run, not by random rows."

CREATE TABLE fault_labels (
    id              SERIAL          PRIMARY KEY,
    run_id          TEXT            NOT NULL,            -- groups rows from one injection run (for train/test splits)
    scenario        TEXT            NOT NULL,            -- scenario name, e.g. "cpu_stress_30s"
    service_id      INTEGER         NOT NULL REFERENCES services (id),
    incident_id     INTEGER         REFERENCES incidents (id),
    fault_type      TEXT            NOT NULL,            -- e.g. "cpu_overload", "memory_leak", "network_partition"
    start_time      TIMESTAMPTZ     NOT NULL,            -- when the fault was injected
    end_time        TIMESTAMPTZ     NOT NULL,            -- when the fault was removed
    notes           TEXT                                 -- free-form observations about this run
);

CREATE INDEX idx_fault_labels_run     ON fault_labels (run_id);
CREATE INDEX idx_fault_labels_service ON fault_labels (service_id);

COMMENT ON TABLE  fault_labels              IS 'Ground-truth labels from controlled fault-injection scenarios.';
COMMENT ON COLUMN fault_labels.run_id       IS 'Identifies one injection run; used for train/test splitting by run.';
COMMENT ON COLUMN fault_labels.scenario     IS 'Human-readable scenario name.';
COMMENT ON COLUMN fault_labels.fault_type   IS 'Category of injected fault.';
COMMENT ON COLUMN fault_labels.start_time   IS 'Moment the fault was activated.';
COMMENT ON COLUMN fault_labels.end_time     IS 'Moment the fault was deactivated.';
COMMENT ON COLUMN fault_labels.incident_id  IS 'Incident created by the detector for this labeled run, when detected.';


-- Derived model inputs. The JSONB vector contains telemetry features only;
-- run IDs, labels, timestamps, and incident identifiers remain metadata.
CREATE TABLE ml_feature_windows (
    id                  BIGSERIAL       PRIMARY KEY,
    fault_label_id      INTEGER         NOT NULL REFERENCES fault_labels (id) ON DELETE CASCADE,
    run_id              TEXT            NOT NULL,
    service_id          INTEGER         NOT NULL REFERENCES services (id),
    incident_id         INTEGER         NOT NULL REFERENCES incidents (id),
    label               TEXT            NOT NULL,
    feature_version     TEXT            NOT NULL,
    split_group_id      TEXT            NOT NULL,
    window_start        TIMESTAMPTZ     NOT NULL,
    window_end          TIMESTAMPTZ     NOT NULL,
    features            JSONB           NOT NULL,
    metric_sample_count INTEGER         NOT NULL CHECK (metric_sample_count >= 0),
    log_record_count    INTEGER         NOT NULL CHECK (log_record_count >= 0),
    counter_reset_count INTEGER         NOT NULL DEFAULT 0 CHECK (counter_reset_count >= 0),
    created_at          TIMESTAMPTZ     NOT NULL DEFAULT NOW(),
    UNIQUE (fault_label_id, feature_version),
    CHECK (window_end > window_start)
);

CREATE INDEX idx_ml_feature_windows_run ON ml_feature_windows (run_id);
CREATE INDEX idx_ml_feature_windows_split_group ON ml_feature_windows (split_group_id);
CREATE INDEX idx_ml_feature_windows_label ON ml_feature_windows (label);

COMMENT ON TABLE ml_feature_windows IS
    'Derived telemetry feature vectors for labeled fault runs; raw metrics and logs remain unchanged.';
COMMENT ON COLUMN ml_feature_windows.split_group_id IS
    'Run group for evaluation; overlapping telemetry windows share a group to prevent leakage.';
COMMENT ON COLUMN ml_feature_windows.features IS
    'Numeric metric summaries and log severity counts; excludes labels, run IDs, message text, and incident evidence.';

-- One immutable first evaluation per request-lab label. Join fault_labels for
-- the ground truth, keeping it out of the API's inference inputs.
CREATE TABLE IF NOT EXISTS ml_request_evaluations (
    fault_label_id  INTEGER PRIMARY KEY REFERENCES fault_labels (id) ON DELETE CASCADE,
    evaluated_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    model_schema    TEXT NOT NULL,
    model_sha256    TEXT NOT NULL,
    outcome         TEXT NOT NULL CHECK (outcome IN
                       ('not_detected', 'insufficient_evidence', 'abstained', 'correct', 'incorrect')),
    prediction      TEXT,
    model_output    JSONB NOT NULL,
    CHECK ((outcome IN ('correct', 'incorrect')) = (prediction IS NOT NULL))
);

-- Append one assessment per incident and reviewed policy. Ground truth stays separate.
CREATE TABLE IF NOT EXISTS ml_predictions (
    incident_id     INTEGER NOT NULL REFERENCES incidents(id),
    model_sha256    TEXT NOT NULL CHECK (model_sha256 ~ '^[0-9a-f]{64}$'),
    policy_sha256   TEXT NOT NULL CHECK (policy_sha256 ~ '^[0-9a-f]{64}$'),
    evaluated_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    assessment      JSONB NOT NULL CHECK (assessment ? 'status' AND
                       assessment->>'status' IN ('suggestion', 'insufficient_evidence')),
    PRIMARY KEY (incident_id, model_sha256, policy_sha256)
);

-- Pipeline monitoring uses completed stages, including runs with no incident.
CREATE TABLE IF NOT EXISTS ml_pipeline_progress (
    service_id INTEGER REFERENCES services(id),
    policy TEXT NOT NULL,
    last_poll TIMESTAMPTZ,
    counters JSONB NOT NULL DEFAULT '{}',
    PRIMARY KEY (service_id, policy)
);

CREATE TABLE IF NOT EXISTS ml_pipeline_windows (
    id BIGSERIAL PRIMARY KEY,
    service_id INTEGER NOT NULL REFERENCES services(id),
    policy TEXT NOT NULL,
    observed_at TIMESTAMPTZ NOT NULL,
    instance TEXT NOT NULL,
    stage TEXT NOT NULL,
    ordinal BIGINT NOT NULL CHECK (ordinal > 0),
    measurements JSONB NOT NULL,
    UNIQUE (service_id, policy, instance, stage, ordinal)
);

CREATE INDEX IF NOT EXISTS idx_pipeline_history
    ON ml_pipeline_windows (service_id, policy, stage, observed_at DESC);

CREATE TABLE IF NOT EXISTS ml_pipeline_predictions (
    window_id BIGINT PRIMARY KEY REFERENCES ml_pipeline_windows(id),
    evaluated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    assessment JSONB NOT NULL
);
