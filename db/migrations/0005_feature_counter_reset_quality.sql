-- Store counter resets as a data-quality flag instead of a misleading
-- negative first-to-last delta in model features.
ALTER TABLE ml_feature_windows
    ADD COLUMN IF NOT EXISTS counter_reset_count INTEGER NOT NULL DEFAULT 0
    CHECK (counter_reset_count >= 0);
