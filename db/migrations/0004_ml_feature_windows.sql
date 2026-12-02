-- Link controlled ground-truth labels to the detector incident, then store
-- derived feature vectors separately from raw telemetry and incident evidence.
ALTER TABLE fault_labels
    ADD COLUMN IF NOT EXISTS incident_id INTEGER REFERENCES incidents (id);

UPDATE fault_labels
SET incident_id = NULLIF(substring(notes FROM 'incident_id=([0-9]+)'), '')::INTEGER
WHERE incident_id IS NULL
  AND notes ~ 'incident_id=[0-9]+';

COMMENT ON COLUMN fault_labels.incident_id IS
    'Incident created by the detector for this labeled run, when detected.';

CREATE INDEX IF NOT EXISTS idx_fault_labels_incident
    ON fault_labels (incident_id);

CREATE TABLE IF NOT EXISTS ml_feature_windows (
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
    created_at          TIMESTAMPTZ     NOT NULL DEFAULT NOW(),
    UNIQUE (fault_label_id, feature_version),
    CHECK (window_end > window_start)
);

CREATE INDEX IF NOT EXISTS idx_ml_feature_windows_run
    ON ml_feature_windows (run_id);
CREATE INDEX IF NOT EXISTS idx_ml_feature_windows_split_group
    ON ml_feature_windows (split_group_id);
CREATE INDEX IF NOT EXISTS idx_ml_feature_windows_label
    ON ml_feature_windows (label);

COMMENT ON TABLE ml_feature_windows IS
    'Derived telemetry feature vectors for labeled fault runs; raw metrics and logs remain unchanged.';
COMMENT ON COLUMN ml_feature_windows.split_group_id IS
    'Run group for evaluation; overlapping telemetry windows share a group to prevent leakage.';
COMMENT ON COLUMN ml_feature_windows.features IS
    'Numeric metric summaries and log severity counts; excludes labels, run IDs, message text, and incident evidence.';
