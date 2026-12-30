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
