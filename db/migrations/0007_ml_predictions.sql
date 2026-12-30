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
