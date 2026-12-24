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
